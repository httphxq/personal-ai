import asyncio

import config
from memory import contacts_db as cdb
from test_features import make_env, ta, drain


def test_facts_are_capped_and_editable(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch, tag="cap")
    monkeypatch.setattr(cdb, "MAX_FACTS", 3)
    cdb.add_fact(cid, "общее", "моё", "owner")
    for n in range(4):
        cdb.add_fact(cid, "общее", f"авто {n}", "auto")
    texts = {f["fact"] for f in cdb.get_facts_for(cid)}
    assert texts == {"моё", "авто 2", "авто 3"}
    fact = next(f for f in cdb.get_facts_for(cid) if f["fact"] == "авто 3")
    assert cdb.update_fact(cid, fact["id"], "исправлено")
    assert any(f["fact"] == "исправлено" and f["source"] == "owner" for f in cdb.get_facts_for(cid))


def test_history_is_capped_on_paused_chat(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch, tag="hist")
    monkeypatch.setattr(config, "MAX_STORED_MESSAGES", 30)
    monkeypatch.setattr("ai.responder.extract_memory", lambda c, m: [])
    cdb.set_mode(cid, "pause")
    for n in range(31):
        ta.incoming(cid, f"сообщение {n}", offset=-100 + n, tg_id=n + 1)

    async def scenario():
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert cdb.count_messages(cid) <= 30
