"""Подключение автоответчика к Telegram Business.

Бот работает как «чат-бот» твоего бизнес-аккаунта (Настройки → Telegram Business → Чат-боты).
Сообщения собеседников приходят как business_message, ответы уходят с business_connection_id —
то есть в чате они выглядят как отправленные тобой, а собеседник видит «печатает…».
"""
import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from ai.engine import AutoReplyEngine
from config import ADMIN_TELEGRAM_ID
from memory import contacts_db as cdb

log = logging.getLogger("business")


# ---------------------------------------------------------------- transport


class TelegramTransport:
    def __init__(self, bot):
        self.bot = bot

    async def typing(self, contact: dict, seconds: float) -> None:
        """Держит «печатает…» нужное время (статус живёт ~5 секунд, обновляем каждые 4)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + max(0.0, seconds)
        while True:
            remaining = end - loop.time()
            if remaining <= 0:
                break
            try:
                await self.bot.send_chat_action(
                    chat_id=int(contact["tg_chat_id"]),
                    action=ChatAction.TYPING,
                    business_connection_id=contact["bc_id"],
                )
            except TelegramError as exc:
                log.warning("Не удалось показать «печатает…»: %s", exc)
            await asyncio.sleep(min(4.0, remaining))

    async def send_text(self, contact: dict, text: str) -> int | None:
        message = await self.bot.send_message(
            chat_id=int(contact["tg_chat_id"]),
            text=text,
            business_connection_id=contact["bc_id"],
        )
        return message.message_id

    async def mark_read(self, contact: dict, message_id: int | None) -> None:
        reader = getattr(self.bot, "read_business_message", None)
        if message_id is None:
            return
        if reader is None:
            await self._warn_read_failed(
                "эта версия python-telegram-bot не умеет отмечать сообщения прочитанными "
                "(нужна 22.3 или новее: python -m pip install -U python-telegram-bot)"
            )
            return
        try:
            await reader(
                business_connection_id=contact["bc_id"],
                chat_id=int(contact["tg_chat_id"]),
                message_id=int(message_id),
            )
        except Exception as exc:  # noqa: BLE001 — чаще всего у бота нет права читать сообщения
            await self._warn_read_failed(str(exc))

    async def _warn_read_failed(self, reason: str) -> None:
        """Без «прочитано» собеседник видит ответ раньше галочек, поэтому сообщаем владельцу (один раз)."""
        log.warning("Не удалось отметить сообщение прочитанным: %s", reason)
        if getattr(self, "_read_warned", False):
            return
        self._read_warned = True
        try:
            await self.notify_text(
                "⚠️ Не получается отметить сообщения прочитанными, из-за этого «время игнора» не работает: "
                f"{reason}\n\nПроверь: Настройки Telegram → Telegram Business → Чат-боты → этот бот → "
                "право «Читать сообщения» должно быть включено."
            )
        except Exception:  # noqa: BLE001
            log.exception("Не удалось предупредить владельца про «прочитано»")

    async def download_file(self, file_id: str) -> bytes:
        """Скачивает файл (голосовое/кружок) по file_id. Боту доступны файлы до 20 МБ."""
        tg_file = await self.bot.get_file(file_id)
        return bytes(await tg_file.download_as_bytearray())

    async def notify_text(self, text: str) -> None:
        if not ADMIN_TELEGRAM_ID:
            return
        for chunk in split_text(text):
            await self.bot.send_message(chat_id=int(ADMIN_TELEGRAM_ID), text=chunk)

    async def notify_owner(
        self, contact: dict, review_id: int, incoming: str, draft: str | None, reason: str
    ) -> None:
        if not ADMIN_TELEGRAM_ID:
            return
        parts = [f"⚠️ {contact['name']} — нужно твоё решение", f"Причина: {reason}", ""]
        parts.append("Написал(а):\n" + _clip(incoming, 1200))
        if draft:
            parts.append("\nЧерновик ответа:\n" + _clip(draft, 1200))
        else:
            parts.append("\nЧерновик не готовился.")
        if contact["mode"] == "pause":
            parts.append("\n⏸ Контакт на паузе.")
        rows = []
        if draft:
            rows.append(
                [
                    InlineKeyboardButton("✅ Отправить", callback_data=f"rv:s:{review_id}"),
                    InlineKeyboardButton("✏️ Свой текст", callback_data=f"rv:e:{review_id}"),
                ]
            )
        else:
            rows.append([InlineKeyboardButton("✏️ Написать ответ", callback_data=f"rv:e:{review_id}")])
        rows.append(
            [
                InlineKeyboardButton("🙈 Пропустить", callback_data=f"rv:x:{review_id}"),
                InlineKeyboardButton("👤 Контакт", callback_data=f"ct:{contact['id']}"),
            ]
        )
        await self.bot.send_message(
            chat_id=int(ADMIN_TELEGRAM_ID),
            text="\n".join(parts),
            reply_markup=InlineKeyboardMarkup(rows),
        )


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def split_text(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------- разбор сообщений


def describe_message(msg) -> str:
    """Текст сообщения; для медиа — метка вроде «[голосовое сообщение]» (+ подпись)."""
    labels = (
        ("voice", "[голосовое сообщение]"),
        ("video_note", "[видеокружок]"),
        ("photo", "[фото]"),
        ("video", "[видео]"),
        ("animation", "[гифка]"),
        ("audio", "[аудио]"),
        ("document", "[документ]"),
        ("location", "[геопозиция]"),
        ("contact", "[контакт]"),
        ("poll", "[опрос]"),
    )
    parts: list[str] = []
    sticker = getattr(msg, "sticker", None)
    if sticker:
        emoji = getattr(sticker, "emoji", None)
        parts.append(f"[стикер {emoji}]" if emoji else "[стикер]")
    else:
        for attr, label in labels:
            if getattr(msg, attr, None):
                parts.append(label)
                break
    body = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    if body.strip():
        parts.append(body.strip())
    return "\n".join(parts).strip()


MAX_MEDIA_BYTES = 20 * 1024 * 1024


def media_info(msg) -> dict | None:
    """Данные голосового/кружка для расшифровки и паузы «прослушивания»; None для остальных сообщений."""
    for attr, kind in (("voice", "voice"), ("video_note", "video_note")):
        item = getattr(msg, attr, None)
        if not item:
            continue
        size = getattr(item, "file_size", None)
        if size and size > MAX_MEDIA_BYTES:
            return None  # бот не сможет скачать — сработает передача владельцу
        file_id = getattr(item, "file_id", None)
        if not file_id:
            return None
        return {"kind": kind, "file_id": file_id, "duration": int(getattr(item, "duration", 0) or 0)}
    return None


def chat_display_name(chat) -> str:
    name = " ".join(p for p in (getattr(chat, "first_name", None), getattr(chat, "last_name", None)) if p)
    return name or getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id)


# ---------------------------------------------------------------- обработка апдейтов


async def on_any_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Роутер бизнес-апдейтов. Регистрируется отдельной группой, остальные обработчики не мешают."""
    connection = getattr(update, "business_connection", None)
    if connection is not None:
        await handle_connection(connection, context)
        return
    message = getattr(update, "business_message", None)
    if message is not None:
        await handle_business_message(message, context)


async def handle_connection(connection, context: ContextTypes.DEFAULT_TYPE):
    cdb.set_setting(f"bc:{connection.id}", str(connection.user.id))
    enabled = getattr(connection, "is_enabled", True)
    if str(connection.user.id) == ADMIN_TELEGRAM_ID:
        cdb.set_setting("bc_active", connection.id if enabled else "")
    transport: TelegramTransport = context.application.bot_data["transport"]
    if enabled:
        await transport.notify_text(
            "🔌 Бот подключён к бизнес-аккаунту. Новые чаты по умолчанию на паузе — "
            "режим включается в /contacts. В Telegram выбери, в каких чатах бот может отвечать: "
            "Настройки → Telegram Business → Чат-боты."
        )
    else:
        await transport.notify_text("🔌 Бизнес-подключение отключено. Автоответы остановлены.")


async def handle_business_message(msg, context: ContextTypes.DEFAULT_TYPE):
    chat = msg.chat
    if getattr(chat, "type", "private") != "private" or msg.from_user is None:
        return
    if msg.from_user.is_bot:
        return
    engine: AutoReplyEngine = context.application.bot_data["engine"]
    owner_sent = msg.from_user.id != chat.id  # в личном чате id чата = id собеседника
    text = describe_message(msg)
    if not text:
        return

    contact = cdb.get_contact_by_chat(chat.id)
    if contact is None:
        if owner_sent:
            return
        await handle_unknown_chat(msg, text, context)
        return

    bc_id = msg.business_connection_id
    if bc_id and contact.get("bc_id") != bc_id:
        cdb.update_contact(contact["id"], bc_id=bc_id)

    if owner_sent:
        engine.on_owner_message(contact["id"], text, msg.message_id, msg.date)
        return

    username = getattr(chat, "username", None)
    if username and contact.get("tg_username") != username:
        cdb.update_contact(contact["id"], tg_username=username)
    cdb.add_message(
        contact["id"], "contact", text, msg.date, source="live", tg_message_id=msg.message_id,
        media=media_info(msg),
    )
    engine.on_contact_message(contact["id"])


async def handle_unknown_chat(msg, text: str, context: ContextTypes.DEFAULT_TYPE):
    """Чат не привязан к контакту: привязываем по имени или спрашиваем владельца. Пока не привязан — молчим."""
    chat = msg.chat
    if cdb.is_ignored(chat.id):
        return
    pending = context.application.bot_data.setdefault("pending_first", {})
    pending.setdefault(str(chat.id), []).append((text, msg.date, msg.message_id, msg.business_connection_id))
    pending[str(chat.id)] = pending[str(chat.id)][-10:]

    name = chat_display_name(chat)
    transport: TelegramTransport = context.application.bot_data["transport"]
    candidates = [c for c in cdb.find_contacts_by_name(name) if not c.get("tg_chat_id")]
    if len(candidates) == 1:
        contact = candidates[0]
        link_new_chat(contact["id"], chat, msg.business_connection_id, context)
        await transport.notify_text(
            f"🔗 Привязала чат с «{name}» к контакту «{contact['name']}». "
            f"Режим: {cdb.MODE_LABELS[contact['mode']]}. Изменить — /contacts."
        )
        return

    prompted = context.application.bot_data.setdefault("prompted_chats", set())
    if str(chat.id) in prompted:
        return
    prompted.add(str(chat.id))
    rows = []
    free = [c for c in cdb.list_contacts() if not c.get("tg_chat_id")][:6]
    for c in free:
        rows.append([InlineKeyboardButton(f"🔗 {c['name']}", callback_data=f"ln:{c['id']}:{chat.id}")])
    rows.append([InlineKeyboardButton(f"➕ Новый контакт «{name}»"[:60], callback_data=f"nc:{chat.id}")])
    rows.append([InlineKeyboardButton("🚫 Игнорировать этот чат", callback_data=f"ig:{chat.id}")])
    await context.bot.send_message(
        chat_id=int(ADMIN_TELEGRAM_ID),
        text=(
            f"💬 Новый чат: {name}"
            + (f" (@{chat.username})" if getattr(chat, "username", None) else "")
            + "\nПока он не привязан к контакту, бот не отвечает. Привязать к существующему контакту "
            "(с импортированной перепиской) или создать новый?"
        ),
        reply_markup=InlineKeyboardMarkup(rows),
    )


def current_bc_id() -> str | None:
    """Действующее бизнес-подключение владельца (для ручной привязки)."""
    saved = cdb.get_setting("bc_active")
    if saved is not None:
        return saved or None
    # подключение было до обновления: берём из уже привязанных контактов
    return next((c["bc_id"] for c in cdb.list_contacts() if c.get("bc_id")), None)


def link_new_chat(contact_id: int, chat, bc_id, context: ContextTypes.DEFAULT_TYPE):
    """Привязывает чат и сохраняет сообщения, пришедшие до привязки."""
    cdb.link_chat(contact_id, chat.id, getattr(chat, "username", None), bc_id)
    flush_pending_first(contact_id, chat.id, context)


def flush_pending_first(contact_id: int, chat_id, context: ContextTypes.DEFAULT_TYPE):
    pending = context.application.bot_data.get("pending_first", {}).pop(str(chat_id), [])
    for text, date, message_id, _bc in pending:
        cdb.add_message(contact_id, "contact", text, date, source="live", tg_message_id=message_id)
    context.application.bot_data.get("prompted_chats", set()).discard(str(chat_id))
