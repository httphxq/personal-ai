import asyncio
import io
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import config
import memory.database as db
from memory import contacts_db as cdb

EXPORT_HTML = """<html><body><div class="page_header"><div class="content"><div class="text bold">Макс Тестов</div></div></div>
<div class="page_body chat_page"><div class="history">
<div class="message service" id="message-1"><div class="body details">12 March 2024</div></div>
<div class="message default clearfix" id="message1"><div class="body">
<div class="pull_right date details" title="12.03.2024 18:05:33 UTC+03:00">18:05</div>
<div class="from_name">Макс Тестов</div><div class="text">Привет<br>как дела?</div></div></div>
<div class="message default clearfix joined" id="message2"><div class="body"><div class="pull_right date details" title="12.03.2024 18:06:00 UTC+03:00">18:06</div><div class="text">Ты где?</div></div></div>
<div class="message default clearfix" id="message3"><div class="body"><div class="pull_right date details" title="12.03.2024 18:20:10 UTC+03:00">18:20</div>
<div class="from_name">Аня</div><div class="text">ахах привет)) в универе</div></div></div>
<div class="message default clearfix" id="message4"><div class="body"><div class="pull_right date details" title="12.03.2024 18:22:10 UTC+03:00">18:22</div>
<div class="from_name">Макс Тестов</div><div class="media_wrap clearfix"><a class="media clearfix pull_left block_link media_voice_message" href="v.ogg"><div class="body"><div class="title bold">Voice message</div></div></a></div></div></div>
</div></div></body></html>"""


def setup_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.init_db()


# ------------------------------------------------------------------ импорт


def test_parse_export_roles_and_media():
    from importer.telegram_html import parse_export, to_db_items

    chat = parse_export("messages.html", EXPORT_HTML.encode())
    assert chat.contact_name == "Макс Тестов"
    assert chat.owner_name == "Аня"
    items = to_db_items(chat)
    assert [i["role"] for i in items] == ["contact", "contact", "me", "contact"]
    assert items[0]["content"] == "Привет\nкак дела?"
    assert items[3]["content"] == "[голосовое сообщение]"
    assert items[0]["sent_at"] == datetime(2024, 3, 12, 15, 5, 33, tzinfo=timezone.utc)


def test_parse_zip_with_several_files():
    from importer.telegram_html import parse_export

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ChatExport/messages.html", EXPORT_HTML)
        zf.writestr("ChatExport/messages2.html", EXPORT_HTML.replace("12.03.2024", "13.03.2024"))
    chat = parse_export("export.zip", buf.getvalue())
    assert len(chat.messages) == 8


def test_group_chat_rejected():
    from importer.telegram_html import ImportError_, parse_export

    third = EXPORT_HTML.replace(
        "</div></div></body></html>",
        '<div class="message default clearfix" id="message9"><div class="body">'
        '<div class="pull_right date details" title="12.03.2024 19:00:00 UTC+03:00">19:00</div>'
        '<div class="from_name">Третий</div><div class="text">я тут</div></div></div></div></div></body></html>',
    )
    try:
        parse_export("messages.html", third.encode())
    except ImportError_:
        return
    raise AssertionError("Группа должна отклоняться")


def test_owner_hint_overrides_detection():
    from importer.telegram_html import parse_export

    chat = parse_export("messages.html", EXPORT_HTML.encode(), owner_hint="Макс Тестов")
    assert chat.owner_name == "Макс Тестов"
    assert chat.contact_name == "Аня"


# ------------------------------------------------------------------ база контактов


def test_contacts_db_basics(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 555, "max")
    assert cdb.get_contact_by_chat(555)["id"] == cid
    assert cdb.get_contact(cid)["mode"] == "pause"  # новый контакт всегда на паузе

    now = datetime.now(timezone.utc)
    assert cdb.add_message(cid, "contact", "привет", now)
    assert not cdb.add_message(cid, "contact", "привет", now)  # дубль
    cdb.add_message(cid, "me", "хай", now + timedelta(seconds=5))
    cdb.add_message(cid, "contact", "как дела", now + timedelta(seconds=10))
    cdb.add_message(cid, "contact", "ау", now + timedelta(seconds=11))
    assert [m["content"] for m in cdb.get_unanswered(cid)] == ["как дела", "ау"]

    cdb.add_fact(cid, "учёба", "учится на 3 курсе")
    assert not cdb.add_fact(cid, "учёба", "учится на 3 курсе")
    assert len(cdb.get_facts_for(cid)) == 1

    pid = cdb.add_pattern(cid, "не используй эмодзи")
    assert cdb.toggle_pattern(cid, pid) is False
    assert cdb.get_patterns(cid, only_enabled=True) == []
    cdb.toggle_pattern(cid, pid)
    assert len(cdb.get_patterns(cid, only_enabled=True)) == 1

    # у разных контактов память и история раздельные
    other = cdb.create_contact("Оля", 777)
    assert cdb.get_facts_for(other) == [] and cdb.get_recent_messages(other) == []

    cdb.delete_contact(cid)
    assert cdb.get_contact(cid) is None and cdb.get_recent_messages(cid) == []


def test_link_chat_moves_between_contacts(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    a = cdb.create_contact("A", 1)
    b = cdb.create_contact("B")
    cdb.link_chat(b, 1, "bb", "bc")
    assert cdb.get_contact(a)["tg_chat_id"] is None
    assert cdb.get_contact_by_chat(1)["id"] == b


def test_review_resolves_once(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("A", 1)
    rid = cdb.create_review(cid, "вопрос", "ответ", "причина")
    assert cdb.resolve_review(rid, "sent")
    assert not cdb.resolve_review(rid, "sent")  # двойной клик не отправит дважды
    cdb.reopen_review(rid)
    assert cdb.resolve_review(rid, "dismissed")


def test_swap_import_roles(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("A")
    now = datetime.now(timezone.utc)
    cdb.add_message(cid, "contact", "x", now, source="import")
    cdb.add_message(cid, "me", "y", now + timedelta(seconds=1), source="import")
    cdb.add_message(cid, "contact", "live", now + timedelta(seconds=2), source="live")
    cdb.swap_import_roles(cid)
    roles = {m["content"]: m["role"] for m in cdb.get_all_messages(cid)}
    assert roles == {"x": "me", "y": "contact", "live": "contact"}


def test_takeover_window():
    now = datetime.now(timezone.utc)
    fresh = {"last_owner_activity_at": cdb.ts(now - timedelta(minutes=5))}
    stale = {"last_owner_activity_at": cdb.ts(now - timedelta(minutes=60))}
    assert cdb.takeover_active(fresh, 20, now)
    assert not cdb.takeover_active(stale, 20, now)
    assert not cdb.takeover_active(fresh, 0, now)
    assert not cdb.takeover_active({}, 20, now)


# ------------------------------------------------------------------ профиль и примеры


def _chat(n=40):
    base = datetime(2024, 3, 1, tzinfo=timezone.utc)
    msgs = []
    for i in range(n):
        t = base + timedelta(minutes=i * 10)
        msgs.append({"role": "contact", "content": f"как тренировка {i}?", "sent_at": cdb.ts(t)})
        msgs.append({"role": "me", "content": "ахах норм \U0001F602", "sent_at": cdb.ts(t + timedelta(minutes=2))})
        msgs.append({"role": "me", "content": "а ты?", "sent_at": cdb.ts(t + timedelta(minutes=3))})
    return msgs


def test_style_stats_and_examples():
    from ai.profile import compute_style_stats, render_profile, select_examples

    msgs = _chat()
    stats = compute_style_stats(msgs)
    assert stats["from_me"] == 80 and stats["from_contact"] == 40
    assert stats["my_style"]["pct_with_emoji"] == 50.0
    assert stats["my_style"]["avg_messages_in_a_row"] == 2
    assert stats["reply_delay_seconds"]["median"] == 120
    assert "норм" not in stats["my_style"]["top_laughs"]  # «ор» внутри слова — не смех
    examples = select_examples(msgs, "как тренировка?", 4)
    assert 1 <= len(examples) <= 4 and examples[0][1].startswith("ахах")
    assert "ЦИФРЫ СТИЛЯ" in render_profile({"relationship_summary": "друзья"}, stats)


def test_placeholders_excluded_from_style():
    from ai.profile import compute_style_stats

    msgs = _chat(10) + [
        {"role": "me", "content": "[фото]", "sent_at": cdb.ts(datetime(2025, 1, 1, tzinfo=timezone.utc))}
    ]
    assert compute_style_stats(msgs)["my_style"]["avg_chars"] < 15


# ------------------------------------------------------------------ фильтры и ответ


def test_filters_new_rules():
    from security.filters import classify_message, should_handoff

    assert classify_message("ты бот?") == "identity"
    assert classify_message("Привет, как дела?") == "normal"
    for mode in ("auto", "careful"):
        assert should_handoff("identity", mode) and should_handoff("money", mode)
    assert should_handoff("meeting", "careful") and not should_handoff("meeting", "auto")
    assert not should_handoff("normal", "auto")


def test_parse_result_guards():
    from ai.responder import parse_result

    ok = parse_result({"messages": ["привет", "как дела"], "risk": "none", "reason": ""})
    assert ok.parts == ["привет", "как дела"] and ok.risk == "none"
    assert parse_result({"messages": "один", "risk": "bad"}).risk == "complex"
    leak = parse_result({"messages": ["Я языковая модель"], "risk": "none"})
    assert leak.risk == "critical"
    assert parse_result({"messages": []}).error
    assert parse_result("мусор").error
    dup = parse_result({"messages": ["то же"], "risk": "none"}, last_own="то же")
    assert dup.risk == "complex"
    assert len(parse_result({"messages": list("abcdefg")}).parts) == 3


def test_prompt_contains_patterns_facts_examples(tmp_path, monkeypatch):
    from ai import responder

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    for m in _chat(10):
        cdb.add_message(cid, m["role"], m["content"], m["sent_at"], source="import")
    cdb.add_pattern(cid, "не используй эмодзи")
    cdb.add_pattern(cid, "спрашивает про учёбу => отвечай коротко")
    cdb.add_fact(cid, "учёба", "сдаёт сессию в январе")
    cdb.save_profile(cid, {"relationship_summary": "друзья со школы"}, cdb.get_stats(cdb.get_contact(cid)) or {})
    contact = cdb.get_contact(cid)
    incoming = [{"content": "как тренировка?", "id": 1}]
    prompt = responder.build_prompt(contact, incoming)
    for needle in ("не используй эмодзи", "=> отвечай коротко", "сдаёт сессию", "друзья со школы",
                   "ПРИМЕРЫ РЕАЛЬНЫХ ОТВЕТОВ", "как тренировка?"):
        assert needle in prompt, needle
    assert "ты ИИ" not in responder.RESPONDER_SYSTEM.split("ЖЁСТКИЕ")[0]


# ------------------------------------------------------------------ движок автоответа


class FakeTransport:
    def __init__(self, fail_send=False):
        self.events, self.notified, self.texts = [], [], []
        self._id = 1000
        self.fail_send = fail_send

    async def typing(self, contact, seconds):
        self.events.append(("typing", round(seconds, 1)))

    async def send_text(self, contact, text):
        if self.fail_send:
            raise RuntimeError("boom")
        self._id += 1
        self.events.append(("send", text))
        return self._id

    async def mark_read(self, contact, message_id):
        self.events.append(("read", message_id))

    async def notify_owner(self, contact, review_id, incoming, draft, reason):
        self.notified.append({"review": review_id, "incoming": incoming, "draft": draft, "reason": reason})

    async def notify_text(self, text):
        self.texts.append(text)


def make_env(tmp_path, monkeypatch, mode="auto", result=None, calls=None, tag="db"):
    from ai.engine import AutoReplyEngine
    from ai.responder import ReplyResult

    setup_db(tmp_path / tag, monkeypatch)
    for name, value in (("DEBOUNCE_SECONDS", 0.0), ("REPLY_DELAY_MIN", 0.0), ("REPLY_DELAY_MAX", 0.0),
                        ("OWNER_TAKEOVER_MINUTES", 20), ("MAX_AUTO_REPLIES_PER_HOUR", 20)):
        monkeypatch.setattr(config, name, value)
    cid = cdb.create_contact("Макс", 555, "max", mode=mode)
    cdb.update_contact(cid, bc_id="bc1")
    transport = FakeTransport()

    def generate(contact, incoming):
        if calls is not None:
            calls.append([m["content"] for m in incoming])
        return result or ReplyResult(parts=["привет!", "как ты?"], risk="none")

    async def fast_sleep(_):
        await asyncio.sleep(0)

    engine = AutoReplyEngine(transport, generate=generate, sleep=fast_sleep)
    return engine, transport, cid


async def drain(engine):
    while engine._background:
        await asyncio.gather(*list(engine._background), return_exceptions=True)


def incoming(cid, text, offset=0, tg_id=None):
    cdb.add_message(cid, "contact", text, datetime.now(timezone.utc) + timedelta(seconds=offset),
                    source="live", tg_message_id=tg_id)


def sent(transport):
    return [e[1] for e in transport.events if e[0] == "send"]


def test_auto_replies_with_typing_before_each_part(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)

    async def scenario():
        incoming(cid, "привет, как дела?", tg_id=42)
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    kinds = [e[0] for e in tr.events]
    assert kinds == ["read", "typing", "send", "typing", "send"]
    assert tr.events[0] == ("read", 42)
    assert sent(tr) == ["привет!", "как ты?"]
    mine = [m for m in cdb.get_all_messages(cid) if m["role"] == "me"]
    assert [m["source"] for m in mine] == ["agent", "agent"]
    assert tr.notified == []


def test_pause_and_global_pause_send_nothing(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="pause")

    async def scenario():
        incoming(cid, "привет")
        engine.on_contact_message(cid)
        cdb.set_mode(cid, "auto")
        cdb.set_global_pause(True)
        incoming(cid, "эй", 1)
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert tr.events == [] and tr.notified == []


def test_burst_of_messages_gets_single_reply(tmp_path, monkeypatch):
    calls = []
    engine, tr, cid = make_env(tmp_path, monkeypatch, calls=calls)

    async def scenario():
        for i, text in enumerate(["привет", "ты тут?", "ответь"]):
            incoming(cid, text, i)
            engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert calls == [["привет", "ты тут?", "ответь"]]
    assert len(sent(tr)) == 2


def test_owner_message_cancels_and_blocks_bot(tmp_path, monkeypatch):
    calls = []
    engine, tr, cid = make_env(tmp_path, monkeypatch, calls=calls)

    async def scenario():
        incoming(cid, "привет")
        engine.on_contact_message(cid)
        assert engine.on_owner_message(cid, "сама отвечу", 900)
        incoming(cid, "ок", 3)
        engine.on_contact_message(cid)  # в окне takeover — бот молчит
        await drain(engine)

    asyncio.run(scenario())
    assert tr.events == [] and calls == []
    assert cdb.get_contact(cid)["last_owner_activity_at"]


def test_takeover_expires(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)
    cdb.update_contact(cid, last_owner_activity_at=cdb.ts(datetime.now(timezone.utc) - timedelta(minutes=45)))

    async def scenario():
        incoming(cid, "привет")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert len(sent(tr)) == 2


def test_own_echo_is_not_treated_as_owner_message(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)
    engine.remember_sent(cid, 77, "привет!")
    assert engine.on_owner_message(cid, "привет!", 77) is False
    assert engine.on_owner_message(cid, "привет!", None) is False  # по тексту, если id не пришёл
    assert cdb.get_contact(cid)["last_owner_activity_at"] is None
    assert cdb.get_all_messages(cid) == []


def test_hard_topics_always_go_to_owner(tmp_path, monkeypatch):
    for mode in ("auto", "careful"):
        engine, tr, cid = make_env(tmp_path, monkeypatch, mode=mode, tag=mode)

        async def scenario():
            incoming(cid, "можешь перевести мне деньги?")
            engine.on_contact_message(cid)
            await drain(engine)

        asyncio.run(scenario())
        assert sent(tr) == []
        assert len(tr.notified) == 1 and "деньги" in tr.notified[0]["reason"]


def test_sincere_bot_question_is_never_answered_by_agent(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="auto")

    async def scenario():
        incoming(cid, "слушай, ты бот или человек?")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert sent(tr) == [] and "бот" in tr.notified[0]["reason"]


def test_meeting_topic_differs_by_mode(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="careful")

    async def careful():
        incoming(cid, "давай встретимся завтра")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(careful())
    assert sent(tr) == [] and len(tr.notified) == 1

    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="auto", tag="second")

    async def auto():
        incoming(cid, "давай встретимся завтра")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(auto())
    assert len(sent(tr)) == 2 and tr.notified == []


def test_model_risk_handling_by_mode(tmp_path, monkeypatch):
    from ai.responder import ReplyResult

    complex_result = ReplyResult(parts=["черновик"], risk="complex", reason="не знаю планы")
    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="careful", result=complex_result)

    async def run_it():
        incoming(cid, "что завтра делаешь?")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(run_it())
    assert sent(tr) == [] and tr.notified[0]["draft"] == "черновик"

    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="auto", result=complex_result, tag="b")
    asyncio.run(run_it())
    assert sent(tr) == ["черновик"] and tr.notified == []  # автономный отвечает сам

    critical = ReplyResult(parts=["черновик"], risk="critical", reason="identity")
    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="auto", result=critical, tag="c")
    asyncio.run(run_it())
    assert sent(tr) == [] and len(tr.notified) == 1


def test_model_error_goes_to_owner(tmp_path, monkeypatch):
    from ai.responder import ReplyResult

    engine, tr, cid = make_env(tmp_path, monkeypatch, result=ReplyResult(error="503"))

    async def scenario():
        incoming(cid, "привет")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert sent(tr) == [] and "ошибка модели" in tr.notified[0]["reason"]


def test_media_handling(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)

    async def scenario():
        incoming(cid, "[голосовое сообщение]")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert sent(tr) == [] and "голосовое" in tr.notified[0]["reason"]

    engine, tr, cid = make_env(tmp_path, monkeypatch, tag="stickers")

    async def stickers():
        incoming(cid, "[стикер \U0001F602]")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(stickers())
    assert tr.events == [] and tr.notified == []


def test_rate_limit_pauses_contact(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "MAX_AUTO_REPLIES_PER_HOUR", 2)
    now = datetime.now(timezone.utc)
    cdb.add_message(cid, "me", "a", now - timedelta(minutes=5), source="agent")
    cdb.add_message(cid, "me", "b", now - timedelta(minutes=4), source="agent")

    async def scenario():
        incoming(cid, "эй", -60)
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert sent(tr) == [] and cdb.get_contact(cid)["mode"] == "pause"


def test_send_as_owner_records_and_types(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="careful")

    async def scenario():
        await engine.send_as_owner(cdb.get_contact(cid), "вот мой ответ")

    asyncio.run(scenario())
    assert [e[0] for e in tr.events] == ["typing", "send"]
    last = cdb.last_message(cid, "me")
    assert last["content"] == "вот мой ответ" and last["source"] == "owner_approved"
    assert engine.is_own_echo(cid, None, "вот мой ответ")


def test_humanize_bounds(monkeypatch):
    from ai import humanize

    monkeypatch.setattr(config, "REPLY_DELAY_MIN", 4.0)
    monkeypatch.setattr(config, "REPLY_DELAY_MAX", 45.0)
    for stats in (None, {"reply_delay_seconds": {"median": 5}}, {"reply_delay_seconds": {"median": 7200}}):
        for _ in range(50):
            assert 4.0 <= humanize.read_delay(stats) <= 45.0
    short = humanize.typing_duration("ок")
    long_ = humanize.typing_duration("очень длинное сообщение " * 40)
    assert 1.2 <= short < long_ <= config.TYPING_MAX_SECONDS


def test_parse_newer_export_format():
    """Новый формат Telegram Desktop: дата «4 December 2026, 01:07:14» и имя чата в .name.bold."""
    from importer.telegram_html import parse_export

    html = (
        '<html><body><div class="page_header chat_header"><div class="content bubble"><div class="body">'
        '<div class="name bold">Цветочница</div></div></div></div><div class="history">'
        '<div class="message default clearfix"><div class="body">'
        '<div class="pull_right date details" title="4 December 2026, 01:07:14">01:07</div>'
        '<div class="from_name">\nЦветочница\n</div><div class="text">\nпривет\n</div></div></div>'
        '<div class="message default clearfix"><div class="body">'
        '<div class="pull_right date details" title="4 December 2026, 01:08:00">01:08</div>'
        '<div class="from_name">\nAnastasiya\n</div><div class="text">\nхай\n</div></div></div>'
        '</div></body></html>'
    )
    chat = parse_export("messages_3.html", html.encode())
    assert chat.contact_name == "Цветочница" and chat.owner_name == "Anastasiya"
    assert [m["content"] for m in chat.messages] == ["привет", "хай"]
