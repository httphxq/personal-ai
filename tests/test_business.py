"""Проверка Telegram-адаптера на подставных объектах (без сети и без реального telegram, если его нет)."""
import asyncio
import sys
import types
from datetime import datetime, timezone
from types import SimpleNamespace

import memory.database as db
from memory import contacts_db as cdb


def _install_telegram_stub():
    try:
        import telegram  # noqa: F401
        import telegram.ext  # noqa: F401
        return
    except ImportError:
        pass
    tg = types.ModuleType("telegram")
    tg.Update = type("Update", (), {"ALL_TYPES": []})
    tg.InlineKeyboardButton = lambda text, callback_data=None: SimpleNamespace(text=text, callback_data=callback_data)
    tg.InlineKeyboardMarkup = lambda rows: SimpleNamespace(inline_keyboard=rows)
    const = types.ModuleType("telegram.constants")
    const.ChatAction = SimpleNamespace(TYPING="typing")
    err = types.ModuleType("telegram.error")
    err.TelegramError = type("TelegramError", (Exception,), {})
    ext = types.ModuleType("telegram.ext")
    ext.ContextTypes = SimpleNamespace(DEFAULT_TYPE=object)
    sys.modules.update({"telegram": tg, "telegram.constants": const, "telegram.error": err, "telegram.ext": ext})


_install_telegram_stub()

from telegram_integration import business  # noqa: E402


class FakeBot:
    def __init__(self):
        self.actions, self.messages = [], []

    async def send_chat_action(self, chat_id, action, business_connection_id=None):
        self.actions.append((chat_id, action, business_connection_id))

    async def send_message(self, chat_id, text, business_connection_id=None, reply_markup=None):
        self.messages.append({"chat_id": chat_id, "text": text, "bc": business_connection_id, "markup": reply_markup})
        return SimpleNamespace(message_id=900 + len(self.messages))


class FakeEngine:
    def __init__(self):
        self.contact_calls, self.owner_calls = [], []

    def on_contact_message(self, contact_id):
        self.contact_calls.append(contact_id)

    def on_owner_message(self, contact_id, text, message_id, sent_at=None):
        self.owner_calls.append((contact_id, text, message_id))


def make_context(bot):
    transport = business.TelegramTransport(bot)
    app = SimpleNamespace(bot_data={"engine": FakeEngine(), "transport": transport})
    return SimpleNamespace(application=app, bot=bot)


def make_msg(chat_id=555, from_id=555, text="привет", name="Макс", bc="bc1", chat_type="private", is_bot=False, **extra):
    chat = SimpleNamespace(id=chat_id, type=chat_type, first_name=name, last_name=None, username="max", title=None)
    base = dict(
        chat=chat, from_user=SimpleNamespace(id=from_id, is_bot=is_bot), text=text, caption=None,
        business_connection_id=bc, message_id=10, date=datetime.now(timezone.utc),
        voice=None, video_note=None, photo=None, video=None, animation=None, audio=None, document=None,
        location=None, contact=None, poll=None, sticker=None,
    )
    base.update(extra)
    return SimpleNamespace(**base)


def setup_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "b.db")
    db.init_db()


def test_describe_message_labels():
    assert business.describe_message(make_msg(text="привет")) == "привет"
    assert business.describe_message(make_msg(text=None, voice=object())) == "[голосовое сообщение]"
    assert business.describe_message(make_msg(text=None, sticker=SimpleNamespace(emoji="😂"))) == "[стикер 😂]"
    both = make_msg(text=None, photo=[1], caption="смотри")
    assert business.describe_message(both) == "[фото]\nсмотри"


def test_contact_message_is_saved_and_engine_triggered(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 555, mode="auto")
    ctx = make_context(FakeBot())

    asyncio.run(business.handle_business_message(make_msg(), ctx))
    assert ctx.application.bot_data["engine"].contact_calls == [cid]
    assert cdb.get_contact(cid)["bc_id"] == "bc1"
    saved = cdb.get_recent_messages(cid)
    assert saved[-1]["role"] == "contact" and saved[-1]["tg_message_id"] == 10


def test_owner_message_goes_to_takeover(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 555, mode="auto")
    ctx = make_context(FakeBot())
    # сообщение от владельца: from_user.id != chat.id
    asyncio.run(business.handle_business_message(make_msg(from_id=111, text="я сама"), ctx))
    engine = ctx.application.bot_data["engine"]
    assert engine.owner_calls == [(cid, "я сама", 10)] and engine.contact_calls == []


def test_groups_bots_and_empty_messages_are_ignored(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 555, mode="auto")
    ctx = make_context(FakeBot())
    engine = ctx.application.bot_data["engine"]
    asyncio.run(business.handle_business_message(make_msg(chat_type="group"), ctx))
    asyncio.run(business.handle_business_message(make_msg(is_bot=True), ctx))
    asyncio.run(business.handle_business_message(make_msg(text=None), ctx))
    assert engine.contact_calls == [] and cdb.get_recent_messages(cid) == []


def test_unknown_chat_autolinks_by_name_and_keeps_first_message(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", mode="careful")  # импортированный контакт без привязки
    bot = FakeBot()
    ctx = make_context(bot)
    monkeypatch.setattr(business, "ADMIN_TELEGRAM_ID", "111")
    asyncio.run(business.handle_business_message(make_msg(text="первое"), ctx))
    contact = cdb.get_contact(cid)
    assert contact["tg_chat_id"] == "555" and contact["mode"] == "careful"
    assert [m["content"] for m in cdb.get_recent_messages(cid)] == ["первое"]
    assert "Привязала" in bot.messages[-1]["text"]


def test_unknown_chat_prompts_owner_once_and_stays_silent(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cdb.create_contact("Совсем другой")
    bot = FakeBot()
    ctx = make_context(bot)
    monkeypatch.setattr(business, "ADMIN_TELEGRAM_ID", "111")
    for _ in range(3):
        asyncio.run(business.handle_business_message(make_msg(name="Незнакомец"), ctx))
    assert len(bot.messages) == 1  # спросили один раз
    buttons = [b.callback_data for row in bot.messages[0]["markup"].inline_keyboard for b in row]
    assert any(b.startswith("ln:") for b in buttons) and any(b.startswith("nc:") for b in buttons)
    assert any(b.startswith("ig:") for b in buttons)
    assert all(m["bc"] is None for m in bot.messages)  # собеседнику ничего не отправлено
    assert ctx.application.bot_data["engine"].contact_calls == []


def test_ignored_chat_is_silent(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cdb.ignore_chat(555)
    bot = FakeBot()
    ctx = make_context(bot)
    asyncio.run(business.handle_business_message(make_msg(), ctx))
    assert bot.messages == []


def test_transport_sends_through_business_connection_with_typing(tmp_path, monkeypatch):
    bot = FakeBot()
    transport = business.TelegramTransport(bot)
    contact = {"tg_chat_id": "555", "bc_id": "bc1"}

    async def scenario():
        await transport.typing(contact, 0.05)
        return await transport.send_text(contact, "привет")

    message_id = asyncio.run(scenario())
    assert bot.actions and bot.actions[0] == (555, "typing", "bc1")
    assert bot.messages[0]["bc"] == "bc1" and bot.messages[0]["chat_id"] == 555
    assert message_id == 901


def test_notify_owner_has_review_buttons(tmp_path, monkeypatch):
    bot = FakeBot()
    monkeypatch.setattr(business, "ADMIN_TELEGRAM_ID", "111")
    transport = business.TelegramTransport(bot)
    contact = {"id": 3, "name": "Макс", "mode": "careful"}
    asyncio.run(transport.notify_owner(contact, 9, "деньги?", "черновик", "деньги"))
    data = [b.callback_data for row in bot.messages[0]["markup"].inline_keyboard for b in row]
    assert "rv:s:9" in data and "rv:e:9" in data and "rv:x:9" in data
    assert "черновик" in bot.messages[0]["text"]


def test_split_text():
    chunks = business.split_text("а\n" * 3000, limit=1000)
    assert all(len(c) <= 1000 for c in chunks) and len(chunks) > 1
