import asyncio
from test_features import ignore_env, run_incoming, sent, ta, cdb, drain, config


def test_sleep_then_wake_skips_waits_once(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, 6420, tag="night")
    monkeypatch.setattr(config, "DEBOUNCE_SECONDS", 6.0)

    async def night():
        engine.go_to_sleep()
        ta.incoming(cid, "ты спишь?", offset=1, tg_id=7)
        engine.on_contact_message(cid)
        await drain(engine)
        assert sent(tr) == [] and tr.events == []
        assert engine.wake_up() == 1
        await drain(engine)

    asyncio.run(night())
    assert sent(tr) and tr.events[0] == ("read", 7)
    assert max(sleeps, default=0) < 5.0, sleeps
    assert engine.state(cid).wake is False
    sleeps.clear()
    run_incoming(engine, cid, text="а сейчас?", seconds_ago=-2)
    assert any(s > 6000 for s in sleeps), sleeps


def test_wake_skips_old_unanswered_and_paused(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, None, tag="oldmsg")
    ta.incoming(cid, "давнее", offset=-100000, tg_id=1)

    async def scenario():
        engine.go_to_sleep()
        assert engine.wake_up() == 0

    asyncio.run(scenario())
    assert sent(tr) == []


def test_sleep_interrupts_waiting_reply(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, 3600, tag="intr")

    async def scenario():
        gate = asyncio.Event()

        async def blocked(seconds):
            if seconds > 1000:
                await gate.wait()

        engine.sleep = blocked
        ta.incoming(cid, "привет", offset=-30, tg_id=3)
        engine.on_contact_message(cid)
        await asyncio.sleep(0.05)
        engine.go_to_sleep()
        await asyncio.sleep(0.05)
        assert sent(tr) == []
        assert engine.wake_up() == 1
        await drain(engine)

    asyncio.run(scenario())
    assert sent(tr)


def test_new_presets_labels():
    assert [cdb.format_delay(n) for n in (420, 780, 1620, 3120, 6420, 8220, 9000)] == [
        "7 мин", "13 мин", "27 мин", "52 мин", "1 ч 47 мин", "2 ч 17 мин", "2.5 ч"]
    from telegram_integration import admin
    assert admin.parse_delay("1h47m") == 6420 and admin.parse_delay("2ч 17 мин") == 8220


def test_repeated_button_press_is_silent(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from telegram.error import BadRequest
    from telegram_integration import admin

    replies = []

    async def same(query, context, args):
        raise BadRequest("Message is not modified: same content")

    async def answer(*a, **k):
        pass

    async def reply_text(text, **k):
        replies.append(text)

    monkeypatch.setattr(admin, "is_admin_user", lambda u: True)
    monkeypatch.setitem(admin.CALLBACKS, "ct", same)
    query = SimpleNamespace(data="ct:7", answer=answer, message=SimpleNamespace(reply_text=reply_text))
    context = SimpleNamespace(application=SimpleNamespace(bot_data={}))
    asyncio.run(admin.on_callback(SimpleNamespace(callback_query=query), context))
    assert replies == []
