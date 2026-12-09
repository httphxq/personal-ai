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
from ai import humanize, responder, transcribe, trim
from memory import contacts_db as cdb
from security.filters import CATEGORY_LABELS, classify_message, should_handoff

log = logging.getLogger("autoreply")

SILENT_PREFIXES = ("[стикер", "[гифка")


class Transport(Protocol):
    async def typing(self, contact: dict, seconds: float) -> None: ...
    async def send_text(self, contact: dict, text: str) -> int | None: ...
    async def mark_read(self, contact: dict, message_id: int | None) -> None: ...
    async def download_file(self, file_id: str) -> bytes: ...
    async def notify_owner(
        self, contact: dict, review_id: int, incoming: str, draft: str | None, reason: str
    ) -> None: ...
    async def notify_text(self, text: str) -> None: ...


def is_placeholder(text: str) -> bool:
    t = text.strip()
    return t.startswith("[") and t.endswith("]") and "\n" not in t


def _has_voice(incoming: list[dict]) -> bool:
    """В пачке есть голосовое или кружок."""
    return any(m.get("media_kind") in ("voice", "video_note") for m in incoming)


@dataclass
class ChatState:
    task: asyncio.Task | None = None
    phase: str = "idle"  # idle | waiting | generating | typing | sending
    dirty: bool = False
    handed_off_upto: int = 0
    immediate: bool = False  # «общаться сейчас»: один раз пропускаем время игнора
    wake: bool = False  # «подъём»: читаем и отвечаем без пауз, только на эту пачку сообщений
    read_task: asyncio.Task | None = None  # отдельный таймер «прочитано» (не зависит от генерации ответа)
    read_upto: int = 0  # id последнего сообщения контакта, которое уже отмечено прочитанным
    sent: deque = field(default_factory=lambda: deque(maxlen=40))  # (message_id, text, time)


class AutoReplyEngine:
    def __init__(
        self,
        transport: Transport,
        generate: Callable[[dict, list[dict]], responder.ReplyResult] | None = None,
        sleep: Callable[[float], Awaitable] | None = None,
        rng: random.Random | None = None,
        transcribe_fn: Callable[[bytes, str], str] | None = None,
    ):
        self.transport = transport
        self.generate = generate or responder.generate_reply
        self.transcribe = transcribe_fn or transcribe.transcribe_media
        self.sleep = sleep or asyncio.sleep
        self.rng = rng or random.Random()
        self.states: dict[int, ChatState] = {}
        self._background: set[asyncio.Task] = set()
        self._trimming: set[int] = set()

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
        if cdb.is_globally_paused() or cdb.is_sleeping():
            return False
        if not contact.get("tg_chat_id") or not contact.get("bc_id"):
            return False
        return not cdb.takeover_active(contact, config.OWNER_TAKEOVER_MINUTES)

    def cancel_all(self):
        """Отменяет все ещё не отправленные ответы (для общей паузы)."""
        for st in self.states.values():
            if st.task and not st.task.done() and st.phase != "sending":
                st.task.cancel()
            self._cancel_read(st)

    @staticmethod
    def _cancel_read(st: ChatState):
        if st.read_task and not st.read_task.done():
            st.read_task.cancel()
        st.read_task = None

    # ------------------------------------------------------------ отбой / подъём

    def go_to_sleep(self):
        """«Отбой»: бот никому не пишет и не читает. Запоминает, кому не успел ответить."""
        if cdb.is_sleeping():
            return
        waiting = [str(cid) for cid, st in self.states.items() if st.task and not st.task.done()]
        cdb.set_setting("night_waiting", ",".join(waiting))
        cdb.set_setting("night_since", cdb.ts())
        for st in self.states.values():
            st.wake = False
            st.dirty = False
        self.cancel_all()

    def wake_up(self) -> int:
        """«Подъём»: сразу отвечает всем, кто ждёт. Возвращает число таких чатов."""
        since = cdb.sleep_started_at()
        if since is None:
            return 0
        waiting = set((cdb.get_setting("night_waiting", "") or "").split(","))
        cdb.set_setting("night_since", "")
        cdb.set_setting("night_waiting", "")
        count = 0
        for contact in cdb.list_contacts():
            cid = contact["id"]
            incoming = cdb.get_unanswered(cid)
            if not incoming:
                continue
            # старую переписку без ответа не трогаем: только ночные и прерванные отбоем
            arrived_at_night = cdb.parse_ts(incoming[-1]["sent_at"]) >= cdb.parse_ts(since)
            if not arrived_at_night and str(cid) not in waiting:
                continue
            if contact["mode"] == "pause":
                continue
            cdb.update_contact(cid, last_owner_activity_at=None)
            if not self.can_reply(cdb.get_contact(cid)):
                continue
            st = self.state(cid)
            self._cancel_pending(st)
            st.wake = True
            self._start(cid)
            count += 1
        return count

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
        self.schedule_cap(contact_id)  # и на паузе, и во время отбоя
        contact = cdb.get_contact(contact_id)
        if not self.can_reply(contact):
            return
        st = self.state(contact_id)
        self._schedule_read(contact, st)
        if not self._cancel_pending(st):
            return  # идёт отправка по частям — после неё обработка перезапустится
        self._start(contact_id)

    def on_owner_message(self, contact_id: int, text: str, message_id: int | None, sent_at=None):
        """Ты сама написала в чат: бот замолкает на OWNER_TAKEOVER_MINUTES и отменяет свой ответ."""
        if self.is_own_echo(contact_id, message_id, text):
            return False
        cdb.add_message(contact_id, "me", text, sent_at, source="owner", tg_message_id=message_id)
        cdb.update_contact(contact_id, last_owner_activity_at=cdb.ts())
        self.schedule_cap(contact_id)
        st = self.state(contact_id)
        self._cancel_read(st)
        if st.task and not st.task.done() and st.phase != "sending":
            st.task.cancel()
        return True

    def start_now(self, contact_id: int) -> bool:
        """Снимает паузу после твоих сообщений и отвечает на неотвеченное. False, если отвечать не на что."""
        cdb.update_contact(contact_id, last_owner_activity_at=None)
        self.state(contact_id).handed_off_upto = 0
        if not cdb.get_unanswered(contact_id):
            return False
        self.state(contact_id).immediate = True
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
            if st.task is me and not st.dirty:
                st.wake = False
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
        if not st.wake:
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
        if st.wake:
            await self._mark_read(contact, st, incoming[-1])

        incoming = await self._transcribe_pending(contact, st, incoming)
        if incoming is None:
            return  # не удалось расшифровать — владельцу уже передали
        has_media = any(m.get("media_kind") for m in incoming)

        contents = [m["content"] for m in incoming]
        real_text = "\n".join(c for c in contents if not is_placeholder(c))
        if not real_text.strip():
            if all(c.strip().startswith(SILENT_PREFIXES) for c in contents):
                return  # стикеры/гифки — молчим
            await self._handoff(contact, st, None, "media", "", incoming)
            return

        # Голосовые и кружки не проходят «запреты» (деньги, интим, здоровье...): отвечаем как на обычный чат.
        has_voice = _has_voice(incoming)
        category = classify_message(real_text)
        if not has_voice and should_handoff(category, contact["mode"]):
            await self._handoff(contact, st, None, category, "", incoming)
            return

        # Время игнора этого контакта: бот «прочитает» сообщение не раньше, чем через N после того,
        # как оно пришло (отсчёт от первого неотвеченного; новые сообщения таймер не сбрасывают).
        ignore = int(contact.get("read_delay_seconds") or 0)
        if ignore and not st.immediate and not st.wake:
            await self.sleep(self._ignore_remaining(incoming, ignore))
            contact = cdb.get_contact(contact_id)
            if not self.can_reply(contact):
                return
            incoming = cdb.get_unanswered(contact_id)
            if not incoming or incoming[-1]["id"] <= st.handed_off_upto:
                return
            last_in_id = incoming[-1]["id"]
        st.immediate = False

        since = datetime.now(timezone.utc) - timedelta(hours=1)
        limit = self.reply_limit(contact)
        if cdb.count_agent_replies_since(contact_id, since) >= limit:
            cdb.set_mode(contact_id, "pause")
            await self._handoff(
                contact, st, None, "rate_limit",
                f"режим переведён в «Пауза» (лимит {limit}/час)", incoming,
            )
            return

        # «прочитала» → пауза → генерация → «печатает…» → отправка
        if not st.wake:
            if not ignore:
                await self.sleep(humanize.read_delay(cdb.get_stats(contact), self.rng))
            await self._mark_read(contact, st, incoming[-1])

        st.phase = "generating"
        result = await asyncio.to_thread(self.generate, contact, incoming)

        contact = cdb.get_contact(contact_id)
        if not self.can_reply(contact):
            return
        if not self._unchanged(contact_id, last_in_id):
            st.dirty = True  # пока думали, написали ещё — обработаем заново
            return

        if result.error:
            await self._handoff(contact, st, None, "model_error", result.error, incoming)
            return
        # Для голосовых/кружков риск-проверка модели не останавливает ответ; исключение — если в ответ
        # проскочило упоминание ИИ/бота (это защита от раскрытия, а не тема сообщения).
        leaked_ai = result.risk == "critical" and "ИИ/бота" in result.reason
        if result.risk != "none" and (not has_voice or leaked_ai):
            is_identity = "identity" in result.reason.lower()
            critical = result.risk == "critical"
            if contact["mode"] != "auto" or critical:
                category = "identity" if is_identity else ("model_critical" if critical else "model_risk")
                await self._handoff(
                    contact, st, "\n".join(result.parts), category, result.reason, incoming
                )
                return

        if has_media and not st.wake:
            # Имитация «прослушала»: не отвечаем раньше, чем закончилось бы голосовое/кружок.
            await self.sleep(self._listen_remaining(incoming))
            contact = cdb.get_contact(contact_id)
            if not self.can_reply(contact):
                return
            if not self._unchanged(contact_id, last_in_id):
                st.dirty = True
                return

        await self._send_parts(contact, st, result.parts)
        self.spawn(self._maybe_update_memory(contact_id))

    # ------------------------------------------------------------ «прочитано»

    async def _mark_read(self, contact: dict, st: ChatState, message: dict):
        """Отмечает сообщение прочитанным один раз (повторные вызовы для того же сообщения ничего не делают)."""
        if message["id"] <= st.read_upto:
            return
        st.read_upto = message["id"]
        await self.transport.mark_read(contact, message.get("tg_message_id"))

    def _schedule_read(self, contact: dict, st: ChatState):
        """«Время игнора» отсчитывается от прихода сообщения и не зависит от дебаунса, генерации и печати.

        Раньше «прочитано» ставилось внутри общего конвейера — после ожидания пачки, проверок и обращений
        к базе, поэтому реальная задержка была заметно больше выбранной. Теперь у чата есть свой таймер.
        """
        ignore = int(contact.get("read_delay_seconds") or 0)
        if not ignore or st.wake or st.immediate:
            return  # без времени игнора читает конвейер (по твоему обычному ритму)
        if st.read_task and not st.read_task.done():
            return  # таймер уже идёт: на срабатывании он прочитает самое свежее сообщение
        incoming = cdb.get_unanswered(contact["id"])
        if not incoming or self._is_handoff_topic(contact, incoming):
            return  # деньги/интим/здоровье/«ты бот?» бот сразу передаёт тебе и сам не читает
        delay = self._ignore_remaining(incoming, ignore)
        task = asyncio.create_task(self._read_later(contact["id"], st, delay))
        st.read_task = task
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _read_later(self, contact_id: int, st: ChatState, delay: float):
        await self.sleep(delay)
        contact = cdb.get_contact(contact_id)
        if not self.can_reply(contact):
            return
        incoming = cdb.get_unanswered(contact_id)
        if not incoming or self._is_handoff_topic(contact, incoming):
            return
        await self._mark_read(contact, st, incoming[-1])

    @staticmethod
    def _is_handoff_topic(contact: dict, incoming: list[dict]) -> bool:
        if _has_voice(incoming):
            return False
        real_text = "\n".join(m["content"] for m in incoming if not is_placeholder(m["content"]))
        return bool(real_text.strip()) and should_handoff(classify_message(real_text), contact["mode"])

    # ------------------------------------------------------------ лимит, голосовые

    @staticmethod
    def reply_limit(contact: dict) -> int:
        """Лимит автоответов в час: свой у чата, иначе общий из настроек."""
        own = contact.get("max_replies_per_hour")
        return int(own) if own else config.MAX_AUTO_REPLIES_PER_HOUR

    @staticmethod
    def _ignore_remaining(incoming: list[dict], delay: int, now: datetime | None = None) -> float:
        """Сколько ещё ждать до конца времени игнора (от прихода первого неотвеченного сообщения)."""
        now = now or datetime.now(timezone.utc)
        try:
            first = cdb.parse_ts(incoming[0]["sent_at"])
        except (ValueError, KeyError, IndexError):
            return float(delay)
        return max(0.0, (first + timedelta(seconds=delay) - now).total_seconds())

    @staticmethod
    def _unchanged(contact_id: int, last_in_id: int) -> bool:
        fresh = cdb.get_unanswered(contact_id)
        return bool(fresh) and fresh[-1]["id"] == last_in_id

    def _listen_remaining(self, incoming: list[dict], now: datetime | None = None) -> float:
        """Сколько ещё ждать, чтобы ответ не ушёл раньше конца прослушивания всех голосовых/кружков.

        Слушаем по порядку: следующее начинается не раньше, чем пришло и закончилось предыдущее.
        """
        now = now or datetime.now(timezone.utc)
        end: datetime | None = None
        for m in incoming:
            duration = m.get("media_duration")
            if not m.get("media_kind") or not duration:
                continue
            try:
                arrived = cdb.parse_ts(m["sent_at"])
            except ValueError:
                continue
            start = arrived if end is None or arrived > end else end
            end = start + timedelta(seconds=min(float(duration), config.VOICE_LISTEN_MAX_SECONDS))
        if end is None:
            return 0.0
        wait = (end - now).total_seconds()
        if wait <= 0:
            return 0.0
        return wait + self.rng.uniform(0.0, max(0.0, config.VOICE_LISTEN_JITTER))

    async def _transcribe_pending(
        self, contact: dict, st: ChatState, incoming: list[dict]
    ) -> list[dict] | None:
        """Расшифровывает неразобранные голосовые/кружки. None — не вышло (владельцу передано)."""
        pending = [
            m for m in incoming
            if m.get("media_kind") and m.get("media_file_id") and is_placeholder(m["content"])
        ]
        if not pending:
            return incoming
        for m in pending:
            try:
                duration = int(m.get("media_duration") or 0)
                if duration > config.VOICE_MAX_SECONDS:
                    raise ValueError(f"слишком длинное ({duration} с)")
                data = await self.transport.download_file(m["media_file_id"])
                text = await asyncio.to_thread(self.transcribe, data, m["media_kind"])
            except Exception as exc:  # noqa: BLE001
                log.warning("Расшифровка не удалась (контакт %s): %s", contact["id"], exc)
                await self._handoff(
                    contact, st, None, "media", f"не удалось расшифровать: {exc}", incoming
                )
                return None
            cdb.set_message_content(m["id"], transcribe.labeled(m["media_kind"], text))
        return cdb.get_unanswered(contact["id"])

    async def _send_parts(self, contact: dict, st: ChatState, parts: list[str]):
        for index, part in enumerate(parts):
            if index == 0:
                st.phase = "typing"  # до первой отправки ответ ещё можно отменить
            await self.transport.typing(contact, humanize.typing_duration(part, self.rng))
            if cdb.is_sleeping():
                return  # «Отбой» нажали, пока отправляли по частям
            st.phase = "sending"
            st.wake = False  # на следующие сообщения собеседника снова действует время игнора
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

    def schedule_cap(self, contact_id: int):
        """Если сообщений стало больше лимита — удаляет старые в фоне."""
        limit = config.MAX_STORED_MESSAGES
        if limit <= 0 or contact_id in self._trimming or cdb.count_messages(contact_id) <= limit:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._trimming.add(contact_id)
        self.spawn(self._cap(contact_id, limit))

    async def _cap(self, contact_id: int, limit: int):
        try:
            # с запасом 20, чтобы не вызывать модель для фактов на каждое сообщение
            keep = max(1, limit - 20)
            await asyncio.to_thread(trim.trim_contact_history, contact_id, keep)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось обрезать историю контакта %s", contact_id)
        finally:
            self._trimming.discard(contact_id)

    async def trim_history(self, contact_id: int) -> int:
        """Оставляет последние MAX_STORED_MESSAGES сообщений, предварительно сохранив из старых факты."""
        try:
            return await asyncio.to_thread(trim.trim_contact_history, contact_id)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось обрезать историю контакта %s", contact_id)
            return 0

    async def _maybe_update_memory(self, contact_id: int):
        try:
            await self._extract_live_facts(contact_id)
        finally:
            await self.trim_history(contact_id)

    async def _extract_live_facts(self, contact_id: int):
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
            trim.save_facts(contact_id, facts)
            cdb.update_contact(contact_id, memory_cursor=recent[-1]["id"])
        except Exception:  # noqa: BLE001
            log.exception("Не удалось обновить память контакта %s", contact_id)
