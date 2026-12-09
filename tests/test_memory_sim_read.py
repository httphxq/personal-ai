"""«Память обо всех», лимиты 300, контекст ≥20, таймер «прочитано», симулятор."""
import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import test_business  # noqa: F401  — ставит заглушку telegram, если пакета нет
from test_admin_features import FakeMessage, FakeQuery, buttons  # дополняет заглушку telegram

import config
from memory import contacts_db as cdb
from telegram_integration import admin, simulator
from test_autoreply import drain, incoming, make_env, sent, setup_db


def _ctx():
    return SimpleNamespace(user_data={}, application=SimpleNamespace(bot_data={}))


# ------------------------------------------------------------------ память обо всех


def test_all_facts_single_list_with_owner_names(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    a = cdb.create_contact("Влад", 1)
    b = cdb.create_contact("Антон", 2)
    cdb.add_fact(a, "общее", "хоккеист из Канады", "auto")
    cdb.add_fact(b, "люди", "лучший друг", "owner")
    facts = cdb.get_all_facts()
    assert {(f["contact_name"], f["fact"]) for f in facts} == {("Влад", "хоккеист из Канады"), ("Антон", "лучший друг")}
    text, kb = admin.all_memory_view(0)
    assert "👤 Влад" in text and "👤 Антон" in text and "2 шт." in text
    assert any(d.startswith("am:e:") for d in buttons(kb)) and any(d.startswith("am:d:") for d in buttons(kb))
    assert "cl:0" in buttons(kb)


def test_all_memory_empty_and_paging(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    assert "Пока пусто" in admin.all_memory_view(0)[0]
    cid = cdb.create_contact("Макс", 5)
    for n in range(14):
        cdb.add_fact(cid, "общее", f"факт {n}", "auto")
    text, kb = admin.all_memory_view(0)
    assert "стр. 1/3" in text and "am:p:1" in buttons(kb) and "am:p:-1" not in buttons(kb)
    text2, kb2 = admin.all_memory_view(99)  # за пределами — последняя страница
    assert "стр. 3/3" in text2 and "am:p:1" in buttons(kb2)
    assert len(text) < 4000


def test_all_memory_edit_and_delete_flow(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Влад", 1)
    cdb.add_fact(cid, "общее", "старый текст", "auto")
    fact = cdb.get_all_facts()[0]
    ctx = _ctx()

    async def scenario():
        q = FakeQuery()
        await admin.cb_all_memory(q, ctx, ["e", str(fact["id"]), "0"])
        assert "старый текст" in q.replies[0]
        assert ctx.user_data["await"] == {"kind": "edit_fact", "id": fact["id"], "page": 0}
        msg = FakeMessage("новый текст")
        await admin.handle_awaited_text(SimpleNamespace(message=msg), ctx)
        assert "Готово" in msg.replies[0][0]

        q2 = FakeQuery()
        await admin.cb_all_memory(q2, ctx, ["d", str(fact["id"]), "0"])
        assert "Удалить факт про «Влад»" in q2.edits[0][0] and "новый текст" in q2.edits[0][0]
        assert cdb.get_fact(fact["id"]) is not None  # пока не удалили
        q3 = FakeQuery()
        await admin.cb_all_memory(q3, ctx, ["y", str(fact["id"]), "0"])
        assert "Пока пусто" in q3.edits[0][0]

    asyncio.run(scenario())
    assert cdb.get_all_facts() == []


def test_edited_fact_becomes_owner_and_survives_cap(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Влад", 1)
    cdb.add_fact(cid, "общее", "авто", "auto")
    fid = cdb.get_all_facts()[0]["id"]
    assert cdb.update_fact_text(fid, "исправлено мной")
    assert cdb.get_fact(fid)["source"] == "owner"
    assert not cdb.update_fact_text(9999, "x")
    assert cdb.delete_fact_by_id(fid) and not cdb.delete_fact_by_id(fid)


def test_contacts_list_and_help_have_new_buttons(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    assert {"am:p:0", "sm:l"} <= set(buttons(admin.contacts_list_view()[1]))
    cdb.create_contact("Макс", 5)
    assert {"am:p:0", "sm:l"} <= set(buttons(admin.contacts_list_view()[1]))
    assert "/allmemory" in admin.HELP_TEXT and "/stopsim" in admin.HELP_TEXT
    assert admin.CALLBACKS["am"] and admin.CALLBACKS["sm"]


# ------------------------------------------------------------------ лимиты 300 и контекст 20


def test_default_limits_are_300_and_context_at_least_20():
    assert config.MAX_STORED_MESSAGES == 300 and cdb.MAX_FACTS == 300
    assert config.CONTEXT_MESSAGES >= 20


def test_facts_cap_300_per_chat_not_global(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    a = cdb.create_contact("Влад", 1)
    b = cdb.create_contact("Антон", 2)
    for n in range(320):
        cdb.add_fact(a, "общее", f"факт {n}", "auto")
    cdb.add_fact(b, "общее", "у Антона", "auto")
    assert len(cdb.get_facts_for(a)) == 300 and len(cdb.get_facts_for(b)) == 1
    assert "факт 0" not in {f["fact"] for f in cdb.get_facts_for(a)}  # старые удалены


def test_prompt_contains_at_least_last_20_messages(tmp_path, monkeypatch):
    from ai import responder

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    for n in range(40):
        cdb.add_message(cid, "contact" if n % 2 == 0 else "me", f"сообщение номер {n}", base + timedelta(seconds=n))
    prompt = responder.build_prompt(cdb.get_contact(cid), [{"id": 1, "content": "привет", "role": "contact"}])
    for n in range(20, 40):
        assert f"сообщение номер {n}" in prompt
    assert "сообщение номер 5\n" not in prompt


# ------------------------------------------------------------------ «прочитано» по таймеру


def test_read_happens_after_chosen_delay_not_after_reply_pipeline(tmp_path, monkeypatch):
    from ai.engine import AutoReplyEngine
    from ai.responder import ReplyResult
    from test_autoreply import FakeTransport

    engine, tr, cid = make_env(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "DEBOUNCE_SECONDS", 60.0)  # долгий дебаунс: раньше читали только после него
    cdb.update_contact(cid, read_delay_seconds=5)
    stamps = {}

    async def scaled_sleep(seconds):  # 1 «секунда» = 10 мс
        await asyncio.sleep(seconds / 100)

    orig_read, orig_send = tr.mark_read, tr.send_text

    async def read(contact, message_id):
        stamps.setdefault("read", time.monotonic())
        await orig_read(contact, message_id)

    async def send(contact, text):
        stamps.setdefault("send", time.monotonic())
        return await orig_send(contact, text)

    tr.mark_read, tr.send_text = read, send
    engine.sleep = scaled_sleep

    async def scenario():
        incoming(cid, "эй", 0, tg_id=7)
        stamps["start"] = time.monotonic()
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    read_after = stamps["read"] - stamps["start"]
    assert 0.03 <= read_after <= 0.3, read_after  # ≈5 «секунд», а не 60 (дебаунс)
    assert stamps["read"] < stamps["send"]
    assert [e for e in tr.events if e[0] == "read"] == [("read", 7)]  # один раз, без дублей из конвейера
    assert sent(tr)


def test_read_timer_does_not_fire_on_pause_or_owner_takeover(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch, mode="pause")
    cdb.update_contact(cid, read_delay_seconds=5)

    async def scenario():
        incoming(cid, "эй", 0, tg_id=7)
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert not [e for e in tr.events if e[0] == "read"]


def test_transport_warns_owner_once_if_read_fails(tmp_path, monkeypatch):
    from telegram_integration import business
    from test_business import FakeBot

    monkeypatch.setattr(business, "ADMIN_TELEGRAM_ID", "111")
    bot = FakeBot()

    async def boom(**kw):
        raise RuntimeError("no rights to read")

    bot.read_business_message = boom
    tr = business.TelegramTransport(bot)
    contact = {"bc_id": "bc1", "tg_chat_id": "5"}

    async def scenario():
        await tr.mark_read(contact, 1)
        await tr.mark_read(contact, 2)

    asyncio.run(scenario())
    warnings = [m for m in bot.messages if "прочитанными" in m["text"]]
    assert len(warnings) == 1 and "no rights to read" in warnings[0]["text"] and "Читать сообщения" in warnings[0]["text"]


# ------------------------------------------------------------------ симулятор


class _Res:
    def __init__(self, parts, risk="none", reason="", error=None):
        self.parts, self.risk, self.reason, self.error = parts, risk, reason, error


def _sim_update(text):
    return SimpleNamespace(message=FakeMessage(text))


def test_simulator_replies_immediately_and_saves_nothing(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Влад", 1, mode="auto")
    contact = cdb.get_contact(cid)
    ctx = _ctx()
    seen = []

    def gen(c, inc, hist):
        seen.append([h["content"] for h in hist])
        return _Res(["привет!", "как дела?"])

    async def scenario():
        assert not await simulator.handle_text(_sim_update("до старта"), ctx, gen)  # выключен — не трогает
        simulator.begin(ctx, contact)
        u1 = _sim_update("хай")
        assert await simulator.handle_text(u1, ctx, gen)
        assert [r[0] for r in u1.message.replies] == ["привет!", "как дела?"]
        u2 = _sim_update("норм, ты как")
        await simulator.handle_text(u2, ctx, gen)
        return u2

    asyncio.run(scenario())
    assert seen[1] == ["хай", "привет!", "как дела?", "норм, ты как"]  # контекст симулятора держится
    assert cdb.count_messages(cid) == 0 and cdb.get_facts_for(cid) == []  # в историю/память ничего не попало
    assert simulator.end(ctx) and not simulator.active(ctx)


def test_simulator_has_no_delays_or_typing(tmp_path, monkeypatch):
    import inspect

    src = inspect.getsource(simulator)
    assert "sleep" not in src and "typing" not in src.lower().replace("«печатает…»", "")


def test_simulator_notes_handoff_topics_and_errors(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Влад", 1, mode="auto")
    ctx = _ctx()
    simulator.begin(ctx, cdb.get_contact(cid))

    async def scenario():
        u = _sim_update("можешь перевести мне деньги?")
        await simulator.handle_text(u, ctx, lambda c, i, h: _Res(["сейчас гляну"]))
        assert u.message.replies[0][0] == "сейчас гляну"
        assert "передала тебе" in u.message.replies[1][0] and "деньги" in u.message.replies[1][0]

        u2 = _sim_update("привет")
        await simulator.handle_text(u2, ctx, lambda c, i, h: _Res([], error="лимит API"))
        assert "Модель не ответила" in u2.message.replies[0][0]
        assert [h["content"] for h in simulator.active(ctx)["history"]] == ["можешь перевести мне деньги?", "сейчас гляну"]

    asyncio.run(scenario())


def test_simulator_commands_and_callbacks(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Влад", 1)
    ctx = _ctx()

    async def scenario():
        m0 = FakeMessage("/sim")
        await admin.cmd_sim(SimpleNamespace(message=m0), ctx)
        assert f"sm:s:{cid}" in buttons(m0.replies[0][1])
        q = FakeQuery()
        await admin.cb_sim(q, ctx, ["s", str(cid)])
        assert simulator.active(ctx)["contact_id"] == cid and "/stopsim" in q.replies[0]
        m1 = FakeMessage("/stopsim")
        await admin.cmd_stopsim(SimpleNamespace(message=m1), ctx)
        assert "выключен" in m1.replies[0][0] and not simulator.active(ctx)
        m2 = FakeMessage("/stopsim")
        await admin.cmd_stopsim(SimpleNamespace(message=m2), ctx)
        assert "и так не включён" in m2.replies[0][0]

    asyncio.run(scenario())


def test_sim_history_reaches_prompt_but_not_db(tmp_path, monkeypatch):
    from ai import responder

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Влад", 1)
    hist = [{"role": "contact", "content": "тренировочное сообщение", "sent_at": cdb.ts()}]
    prompt = responder.build_prompt(cdb.get_contact(cid), [{"id": 0, "content": "x", "role": "contact"}], sim_history=hist)
    assert "тренировочное сообщение" in prompt and cdb.count_messages(cid) == 0


def test_menu_buttons_route(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cdb.create_contact("Влад", 1)
    ctx = _ctx()
    ctx.user_data["await"] = {"kind": "fact", "id": 1}

    async def scenario():
        m = FakeMessage(admin.MENU_MEMORY)
        assert await admin.handle_menu_button(SimpleNamespace(message=m), ctx)
        assert "Память обо всех" in m.replies[0][0] and "await" not in ctx.user_data
        m2 = FakeMessage(admin.MENU_SIM)
        assert await admin.handle_menu_button(SimpleNamespace(message=m2), ctx)
        assert "симулировать" in m2.replies[0][0]
        assert not await admin.handle_menu_button(SimpleNamespace(message=FakeMessage("обычный текст")), ctx)

    asyncio.run(scenario())


def test_hard_topic_is_not_marked_read_by_timer(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)
    cdb.update_contact(cid, read_delay_seconds=5)

    async def scenario():
        incoming(cid, "переведи мне деньги", 0, tg_id=7)
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert not [e for e in tr.events if e[0] == "read"] and tr.notified  # передано тебе, бот не читал
