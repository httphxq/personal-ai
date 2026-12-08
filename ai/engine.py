"""Движок автоответа. Не зависит от Telegram: отправка/«печатает…»/уведомления идут через transport.

Режимы контакта:
  auto     — отвечает сам; тебе передаёт только жёсткие темы (деньги, интим, здоровье/безопасность,
             вопрос «ты бот?», голосовые/фото) и критичные случаи по оценке модели;
  careful  — отвечает сам на обычные сообщения; всё сложное передаёт тебе с готовым черновиком;
  pause    — ничего не отправляет.
"""
import asyncio
import logging
import random
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Protocol

import config
from ai import humanize, responder
from memory import contacts_db as cdb
from security.filters import CATEGORY_LABELS, classify_message, should_handoff

log = logging.getLogger("autoreply")

SILENT_PREFIXES = ("[стикер", "[гифка")


class Transport(Protocol):
    async def typing(self, contact: dict, seconds: float) -> None: ...
    async def send_text(self, contact: dict, text: str) -> int | None: ...
    async def mark_read(self, contact: dict, message_id: int | None) -> None: ...
    async def notify_owner(
        self, contact: dict, review_id: int, incoming: str, draft: str | None, reason: str
    ) -> None: ...
    async def notify_text(self, text: str) -> None: ...


def is_placeholder(text: str) -> bool:
    t = text.strip()
    return t.startswith("[") and t.endswith("]") and "\n" not in t


@dataclass
class ChatState:
    task: asyncio.Task | None = None
    phase: str = "idle"  # idle | waiting | generating | typing | sending
    dirty: bool = False
    handed_off_upto: int = 0
    sent: deque = field(default_factory=lambda: deque(maxlen=40))  # (message_id, text, time)


class AutoReplyEngine:
    def __init__(
        self,
        transport: Transport,
        generate: Callable[[dict, list[dict]], responder.ReplyResult] | None = None,
        sleep: Callable[[float], Awaitable] | None = None,
        rng: random.Random | None = None,
    ):
        self.transport = transport
        self.generate = generate or responder.generate_reply
        self.sleep = sleep or asyncio.sleep
        self.rng = rng or random.Random()
        self.states: dict[int, ChatState] = {}
        self._background: set[asyncio.Task] = set()

    # ------------------------------------------------------------ состояние

    def state(self, contact_id: int) -> ChatState:
        return self.states.setdefault(int(contact_id), ChatState())

    def _cancel_pending(self, st: ChatState) -> bool:
        """Отменяет ещё не отправленный ответ. Если уже отправляем по частям — помечает dirty."""
        if st.task and not st.task.done():
            if st.phase == "sending":
                st.dirty = True
                return False
            st.task.cancel()
        return True

    def can_reply(self, contact: dict | None) -> bool:
        if not contact or contact["mode"] == "pause":
            return False
        if cdb.is_globally_paused():
            return False
        if not contact.get("tg_chat_id") or not contact.get("bc_id"):
            return False
        return not cdb.takeover_active(contact, config.OWNER_TAKEOVER_MINUTES)

    def cancel_all(self):
        """Отменяет все ещё не отправленные ответы (для общей паузы)."""
        for st in self.states.values():
            if st.task and not st.task.done() and st.phase != "sending":
                st.task.cancel()

    def active_count(self) -> int:
        return sum(1 for st in self.states.values() if st.task and not st.task.done())

    # ------------------------------------------------------------ входящие события

    def remember_sent(self, contact_id: int, message_id: int | None, text: str):
        self.state(contact_id).sent.append((message_id, text.strip(), datetime.now(timezone.utc)))

    def is_own_echo(self, contact_id: int, message_id: int | None, text: str) -> bool:
        """Сообщение, которое бот сам только что отправил (Telegram может вернуть его как update)."""
        now = datetime.now(timezone.utc)
        for sent_id, sent_text, when in self.state(contact_id).sent:
            if message_id is not None and sent_id == message_id:
                return True
            if sent_text and sent_text == text.strip() and now - when < timedelta(seconds=90):
                return True
        return False

    def on_contact_message(self, contact_id: int):
        """Вызывать после сохранения входящего сообщения. Запускает (или перезапускает) обработку."""
        contact = cdb.get_contact(contact_id)
        if not self.can_reply(contact):
            return
        st = self.state(contact_id)
        if not self._cancel_pending(st):
            return  # идёт отправка по частям — после неё обработка перезапустится
        self._start(contact_id)

    def on_owner_message(self, contact_id: int, text: str, message_id: int | None, sent_at=None):
        """Ты сама написала в чат: бот замолкает на OWNER_TAKEOVER_MINUTES и отменяет свой ответ."""
        if self.is_own_echo(contact_id, message_id, text):
            return False
        cdb.add_message(contact_id, "me", text, sent_at, source="owner", tg_message_id=message_id)
        cdb.update_contact(contact_id, last_owner_activity_at=cdb.ts())
        st = self.state(contact_id)
        if st.task and not st.task.done() and st.phase != "sending":
            st.task.cancel()
        return True

    def start_now(self, contact_id: int) -> bool:
        """Снимает паузу после твоих сообщений и отвечает на неотвеченное. False, если отвечать не на что."""
        cdb.update_contact(contact_id, last_owner_activity_at=None)
        self.state(contact_id).handed_off_upto = 0
        if not cdb.get_unanswered(contact_id):
            return False
        self.on_contact_message(contact_id)
        return True

    def _start(self, contact_id: int):
        st = self.state(contact_id)
        task = asyncio.create_task(self._run(contact_id))
        st.task = task
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    # ------------------------------------------------------------ основной конвейер

    async def _run(self, contact_id: int):
        st = self.state(contact_id)
        me = asyncio.current_task()
        st.phase = "waiting"
        try:
            await self._pipeline(contact_id, st)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Ошибка автоответа для контакта %s", contact_id)
            try:
                contact = cdb.get_contact(contact_id)
                if contact:
                    await self._handoff(contact, st, None, "model_error", "внутренняя ошибка")
            except Exception:  # noqa: BLE001
                log.exception("Не удалось уведомить владельца")
        finally:
            if st.task is me:
                st.phase = "idle"
                if st.dirty:
                    st.dirty = False
                    contact = cdb.get_contact(contact_id)
                    if self.can_reply(contact):
                        self._start(contact_id)

    async def _pipeline(self, contact_id: int, st: ChatState):
        await self.sleep(config.DEBOUNCE_SECONDS)  # ждём, пока человек допишет серию сообщений

        contact = cdb.get_contact(contact_id)
        if not self.can_reply(contact):
            return
        incoming = cdb.get_unanswered(contact_id)
        if not incoming:
            return
        last_in_id = incoming[-1]["id"]
        if last_in_id <= st.handed_off_upto:
            return  # на это уже передали владельцу

        contents = [m["content"] for m in incoming]
        real_text = "\n".join(c for c in contents if not is_placeholder(c))
        if not real_text.strip():
            if all(c.strip().startswith(SILENT_PREFIXES) for c in contents):
                return  # стикеры/гифки — молчим
            await self._handoff(contact, st, None, "media", "", incoming)
            return

        category = classify_message(real_text)
        if should_handoff(category, contact["mode"]):
            await self._handoff(contact, st, None, category, "", incoming)
            return

        since = datetime.now(timezone.utc) - timedelta(hours=1)
        if cdb.count_agent_replies_since(contact_id, since) >= config.MAX_AUTO_REPLIES_PER_HOUR:
            cdb.set_mode(contact_id, "pause")
            await self._handoff(
                contact, st, None, "rate_limit",
                f"режим переведён в «Пауза» (лимит {config.MAX_AUTO_REPLIES_PER_HOUR}/час)", incoming,
            )
            return

        # «прочитала» → пауза → генерация → «печатает…» → отправка
        stats = cdb.get_stats(contact)
        await self.sleep(humanize.read_delay(stats, self.rng))
        await self.transport.mark_read(contact, incoming[-1].get("tg_message_id"))

        st.phase = "generating"
        result = await asyncio.to_thread(self.generate, contact, incoming)

        contact = cdb.get_contact(contact_id)
        if not self.can_reply(contact):
            return
        fresh = cdb.get_unanswered(contact_id)
        if not fresh or fresh[-1]["id"] != last_in_id:
            st.dirty = True  # пока думали, написали ещё — обработаем заново
            return

        if result.error:
            await self._handoff(contact, st, None, "model_error", result.error, incoming)
            return
        if result.risk != "none":
            is_identity = "identity" in result.reason.lower()
            critical = result.risk == "critical"
            if contact["mode"] != "auto" or critical:
                category = "identity" if is_identity else ("model_critical" if critical else "model_risk")
                await self._handoff(
                    contact, st, "\n".join(result.parts), category, result.reason, incoming
                )
                return

        await self._send_parts(contact, st, result.parts)
        self.spawn(self._maybe_update_memory(contact_id))

    async def _send_parts(self, contact: dict, st: ChatState, parts: list[str]):
        for index, part in enumerate(parts):
            if index == 0:
                st.phase = "typing"  # до первой отправки ответ ещё можно отменить
            await self.transport.typing(contact, humanize.typing_duration(part, self.rng))
            st.phase = "sending"
            message_id = await self.transport.send_text(contact, part)
            cdb.add_message(contact["id"], "me", part, source="agent", tg_message_id=message_id)
            self.remember_sent(contact["id"], message_id, part)
            if index < len(parts) - 1:
                await self.sleep(humanize.between_parts_pause(self.rng))

    async def send_as_owner(self, contact: dict, text: str, source: str = "owner_approved"):
        """Отправка текста, который ты одобрила/написала сама. Тоже с «печатает…»."""
        st = self.state(contact["id"])
        parts = humanize.clean_parts([text], max_parts=1, max_len=3500)
        if not parts:
            raise ValueError("Пустой текст")
        text = parts[0]
        await self.transport.typing(contact, min(4.0, humanize.typing_duration(text, self.rng)))
        message_id = await self.transport.send_text(contact, text)
        cdb.add_message(contact["id"], "me", text, source=source, tg_message_id=message_id)
        self.remember_sent(contact["id"], message_id, text)
        cdb.update_contact(contact["id"], last_owner_activity_at=cdb.ts())
        st.handed_off_upto = 0

    async def _handoff(
        self,
        contact: dict,
        st: ChatState,
        draft: str | None,
        category: str,
        detail: str = "",
        incoming: list[dict] | None = None,
    ):
        incoming = incoming or cdb.get_unanswered(contact["id"])
        text = "\n".join(m["content"] for m in incoming) or "—"
        if incoming:
            st.handed_off_upto = incoming[-1]["id"]
        label = CATEGORY_LABELS.get(category, category)
        reason = f"{label}: {detail}" if detail else label
        review_id = cdb.create_review(contact["id"], text, draft, reason)
        await self.transport.notify_owner(contact, review_id, text, draft, reason)

    # ------------------------------------------------------------ память контакта

    async def _maybe_update_memory(self, contact_id: int):
        try:
            contact = cdb.get_contact(contact_id)
            if not contact or cdb.count_live_since_cursor(contact) < 14:
                return
            recent = cdb.get_recent_messages(contact_id, 40)
            cursor = int(contact.get("memory_cursor") or 0)
            fresh = [m for m in recent if m["id"] > cursor and m["source"] != "import"]
            if not fresh:
                return
            facts = await asyncio.to_thread(responder.extract_memory, contact, fresh)
            for item in facts[:8]:
                try:
                    cdb.add_fact(
                        contact_id,
                        str(item.get("category", "общее"))[:80],
                        str(item["fact"])[:1000],
                        "auto",
                    )
                except ValueError:
                    continue
            cdb.update_contact(contact_id, memory_cursor=recent[-1]["id"])
        except Exception:  # noqa: BLE001
            log.exception("Не удалось обновить память контакта %s", contact_id)
