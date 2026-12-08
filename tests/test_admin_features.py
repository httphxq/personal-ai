"""Панель владельца: общие паттерны, лимит на чат, команды. Без сети (telegram подменяется заглушкой)."""
import asyncio
import sys
from types import SimpleNamespace

import test_business  # noqa: F401  — ставит заглушку telegram, если пакета нет

tg = sys.modules["telegram"]
for _name in ("KeyboardButton", "KeyboardButtonRequestUsers", "ReplyKeyboardMarkup", "ReplyKeyboardRemove"):
    if not hasattr(tg, _name):
        setattr(tg, _name, lambda *a, **k: SimpleNamespace(args=a, kwargs=k))

import config  # noqa: E402
from memory import contacts_db as cdb  # noqa: E402
from telegram_integration import admin  # noqa: E402

from test_autoreply import setup_db  # noqa: E402


class FakeQuery:
    def __init__(self):
        self.edits, self.replies = [], []
        self.message = SimpleNamespace(reply_text=self._reply)

    async def _reply(self, text, **kw):
        self.replies.append(text)

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))


class FakeMessage:
    def __init__(self, text=""):
        self.text, self.replies = text, []

    async def reply_text(self, text, reply_markup=None, **kw):
        self.replies.append((text, reply_markup))


def buttons(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_global_patterns_view_and_buttons(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    text, kb = admin._patterns_view(cdb.GLOBAL)
    assert "Общие паттерны" in text and "когда можно грубить" in text
    assert "pa:0" in buttons(kb) and "cl:0" in buttons(kb)
    gid = cdb.add_pattern(cdb.GLOBAL, "характер: ироничная")
    text, kb = admin._patterns_view(cdb.GLOBAL)
    assert "характер: ироничная" in text and f"pd:0:{gid}" in buttons(kb) and f"pg:0:{gid}" in buttons(kb)


def test_contacts_list_has_global_button(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    assert "pt:0" in buttons(admin.contacts_list_view()[1])
    cdb.create_contact("Макс", 5)
    assert "pt:0" in buttons(admin.contacts_list_view()[1])


def test_contact_patterns_view_still_works(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    cdb.add_pattern(cid, "не используй эмодзи")
    text, kb = admin._patterns_view(cid)
    assert "Макс" in text and "не используй эмодзи" in text and f"ct:{cid}" in buttons(kb)
    assert "не найден" in admin._patterns_view(999)[0]


def test_rate_limit_menu_and_choices(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "MAX_AUTO_REPLIES_PER_HOUR", 20)
    cid = cdb.create_contact("Макс", 5)
    q, ctx = FakeQuery(), SimpleNamespace(user_data={})
    asyncio.run(admin.cb_rate_limit(q, ctx, [str(cid)]))
    assert "20 в час (по умолчанию)" in q.edits[-1][0] and f"rl:{cid}:10" in buttons(q.edits[-1][1])
    asyncio.run(admin.cb_rate_limit(q, ctx, [str(cid), "10"]))
    assert cdb.get_contact(cid)["max_replies_per_hour"] == 10 and "10 в час (для этого чата)" in q.edits[-1][0]
    asyncio.run(admin.cb_rate_limit(q, ctx, [str(cid), "d"]))
    assert cdb.get_contact(cid)["max_replies_per_hour"] is None
    asyncio.run(admin.cb_rate_limit(q, ctx, [str(cid), "c"]))
    assert ctx.user_data["await"] == {"kind": "rate_limit", "id": cid}


def test_custom_limit_via_text_and_validation(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    for raw, expected in (("15", 15), ("много", None), ("0", None)):
        msg = FakeMessage(raw)
        ctx = SimpleNamespace(user_data={"await": {"kind": "rate_limit", "id": cid}})
        assert asyncio.run(admin.handle_awaited_text(SimpleNamespace(message=msg), ctx))
        assert cdb.get_contact(cid)["max_replies_per_hour"] == (expected if expected else cdb.get_contact(cid)["max_replies_per_hour"])
    assert cdb.get_contact(cid)["max_replies_per_hour"] == 15


def test_limit_command(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    msg = FakeMessage()
    asyncio.run(admin.cmd_limit(SimpleNamespace(message=msg), SimpleNamespace(args=[str(cid), "7"])))
    assert cdb.get_contact(cid)["max_replies_per_hour"] == 7 and "7 в час" in msg.replies[-1][0]
    asyncio.run(admin.cmd_limit(SimpleNamespace(message=msg), SimpleNamespace(args=[str(cid), "default"])))
    assert cdb.get_contact(cid)["max_replies_per_hour"] is None
    asyncio.run(admin.cmd_limit(SimpleNamespace(message=msg), SimpleNamespace(args=[str(cid), "9999"])))
    assert "от 1 до" in msg.replies[-1][0]
    asyncio.run(admin.cmd_limit(SimpleNamespace(message=msg), SimpleNamespace(args=["777", "5"])))
    assert "не найден" in msg.replies[-1][0]


def test_pattern_command_accepts_global_zero(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    msg = FakeMessage()
    asyncio.run(admin.cmd_pattern(SimpleNamespace(message=msg), SimpleNamespace(args=["0", "без", "эмодзи"])))
    assert [p["text"] for p in cdb.get_patterns(cdb.GLOBAL)] == ["без эмодзи"]
    assert "Общий паттерн" in msg.replies[-1][0]
    asyncio.run(admin.cmd_style(SimpleNamespace(message=msg), SimpleNamespace(args=[])))
    assert "без эмодзи" in msg.replies[-1][0]


def test_card_shows_limit_and_storage(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    card = admin.contact_card_text(cdb.get_contact(cid))
    assert "хранится до 300" in card and "по умолчанию" in card
    assert f"rl:{cid}" in buttons(admin.contact_card_keyboard(cdb.get_contact(cid)))


def test_callback_registered_and_pattern_matches():
    import re

    assert "rl" in admin.CALLBACKS and re.match(admin.CALLBACK_PATTERN, "rl:3:10")
    assert re.match(admin.CALLBACK_PATTERN, "pt:0")


def test_parse_delay_variants():
    p = admin.parse_delay
    assert [p(x) for x in ("5s", "30s", "1m", "10m", "1h", "2.5h")] == [5, 30, 60, 600, 3600, 9000]
    assert p("2,5 ч") == 9000 and p("30 сек") == 30 and p("10мин") == 600 and p("45") == 45
    assert p("скоро") is None and p("") is None


def test_read_delay_menu_has_all_presets_and_saves(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    q, ctx = FakeQuery(), SimpleNamespace(user_data={})
    asyncio.run(admin.cb_read_delay(q, ctx, [str(cid)]))
    kb = q.edits[-1][1]
    labels = [b.text for row in kb.inline_keyboard for b in row]
    for label in ("5 сек", "30 сек", "1 мин", "10 мин", "1 ч", "2.5 ч"):
        assert label in labels, labels
    assert "по умолчанию" in q.edits[-1][0]
    asyncio.run(admin.cb_read_delay(q, ctx, [str(cid), "9000"]))
    assert cdb.get_contact(cid)["read_delay_seconds"] == 9000 and "2.5 ч" in q.edits[-1][0]
    asyncio.run(admin.cb_read_delay(q, ctx, [str(cid), "d"]))
    assert cdb.get_contact(cid)["read_delay_seconds"] is None


def test_delay_command_and_card(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    msg = FakeMessage()
    asyncio.run(admin.cmd_delay(SimpleNamespace(message=msg), SimpleNamespace(args=[str(cid), "10m"])))
    assert cdb.get_contact(cid)["read_delay_seconds"] == 600 and "10 мин" in msg.replies[-1][0]
    assert "Время игнора: 10 мин" in admin.contact_card_text(cdb.get_contact(cid))
    asyncio.run(admin.cmd_delay(SimpleNamespace(message=msg), SimpleNamespace(args=[str(cid), "abc"])))
    assert "Формат" in msg.replies[-1][0]
    asyncio.run(admin.cmd_delay(SimpleNamespace(message=msg), SimpleNamespace(args=[str(cid), "48h"])))
    assert "от 1 секунды" in msg.replies[-1][0]
    asyncio.run(admin.cmd_delay(SimpleNamespace(message=msg), SimpleNamespace(args=[str(cid), "default"])))
    assert cdb.get_contact(cid)["read_delay_seconds"] is None
    assert f"rd:{cid}" in buttons(admin.contact_card_keyboard(cdb.get_contact(cid)))
    assert "rd" in admin.CALLBACKS
