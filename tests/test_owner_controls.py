import asyncio
from types import SimpleNamespace

from ai import responder
from ai.engine import AutoReplyEngine
from memory import contacts_db as cdb
from telegram_integration import stoppable
from test_autoreply import setup_db


def make_contact():
    cid = cdb.create_contact("Тест", 500, mode="auto")
    cdb.update_contact(cid, bc_id="bc")
    return cid


def test_start_now_ignores_takeover(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = make_contact()
    cdb.update_contact(cid, last_owner_activity_at=cdb.ts())
    cdb.add_message(cid, "contact", "привет")
    engine = AutoReplyEngine(None)
    started = []
    monkeypatch.setattr(engine, "_start", started.append)
    assert engine.start_now(cid) is True
    assert started == [cid]


def test_patterns_reach_system_prompt_and_check(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = make_contact()
    cdb.add_pattern(cid, "не используй эмодзи")
    systems = []

    def fake(prompt, system=None, temperature=0.7):
        systems.append(system)
        return {"messages": ["ок)" if len(systems) == 1 else "ок"], "risk": "none"}

    monkeypatch.setattr(responder, "generate_json", fake)
    result = responder.generate_reply(cdb.get_contact(cid), [{"content": "привет"}])
    assert "не используй эмодзи" in systems[0]
    assert len(systems) == 2 and result.parts == ["ок"]


def test_stop_cancels_only_latest_command():
    async def scenario():
        context = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        done = []

        async def job(name, seconds):
            await asyncio.sleep(seconds)
            done.append(name)

        first = asyncio.create_task(stoppable.run(context, "первая", job("первая", 0.05)))
        second = asyncio.create_task(stoppable.run(context, "вторая", job("вторая", 10)))
        await asyncio.sleep(0.01)
        assert stoppable.stop_last(context) == "вторая"
        await asyncio.wait_for(asyncio.gather(first, second), 1)
        assert done == ["первая"]

    asyncio.run(scenario())
