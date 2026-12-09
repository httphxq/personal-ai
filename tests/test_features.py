"""Новые функции: лимит на чат, общие паттерны, обрезка памяти до 300, голосовые/кружки."""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import config
import memory.database as db
from memory import contacts_db as cdb

import test_autoreply as ta
import test_business  # noqa: F401  — ставит заглушку telegram, если пакета нет
from test_autoreply import FakeTransport, drain, make_env, sent, setup_db


NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


# ------------------------------------------------------------------ лимит автоответов на чат


def test_per_chat_limit_overrides_default(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "MAX_AUTO_REPLIES_PER_HOUR", 20)
    cdb.update_contact(cid, max_replies_per_hour=2)
    now = NOW()
    cdb.add_message(cid, "me", "a", now - timedelta(minutes=5), source="agent")
    cdb.add_message(cid, "me", "b", now - timedelta(minutes=4), source="agent")

    async def scenario():
        ta.incoming(cid, "эй", -60)
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert sent(tr) == [] and cdb.get_contact(cid)["mode"] == "pause"
    assert "лимит 2/час" in tr.notified[0]["reason"]


def test_other_chat_keeps_default_limit(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "MAX_AUTO_REPLIES_PER_HOUR", 20)
    other = cdb.create_contact("Оля", 777, "olya", mode="auto")
    cdb.update_contact(cid, max_replies_per_hour=1)
    assert engine.reply_limit(cdb.get_contact(cid)) == 1
    assert engine.reply_limit(cdb.get_contact(other)) == 20
    cdb.update_contact(cid, max_replies_per_hour=None)
    assert engine.reply_limit(cdb.get_contact(cid)) == 20


def test_limit_validation(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    for bad in (0, -3, 501):
        try:
            cdb.update_contact(cid, max_replies_per_hour=bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad} должен отклоняться")
    cdb.update_contact(cid, max_replies_per_hour=15)
    assert cdb.get_contact(cid)["max_replies_per_hour"] == 15


# ------------------------------------------------------------------ общие паттерны


def test_global_patterns_in_prompt_and_priority(tmp_path, monkeypatch):
    from ai import responder

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    cdb.add_pattern(cdb.GLOBAL, "характер: прямая и ироничная; грубить можно только друзьям в шутку")
    cdb.add_pattern(cdb.GLOBAL, "словечки: «жесть», «го»")
    cdb.add_pattern(cid, "с Максом не шути про работу")
    prompt = responder.build_prompt(cdb.get_contact(cid), [{"content": "привет", "id": 1}])
    assert "ОБЩИЕ ПАТТЕРНЫ ВЛАДЕЛЬЦА" in prompt and "грубить можно только друзьям" in prompt
    assert "ПАТТЕРНЫ ДЛЯ ЭТОГО ЧЕЛОВЕКА" in prompt and "не шути про работу" in prompt
    # другой контакт видит общие, но не чужие
    other = cdb.create_contact("Оля", 6)
    prompt2 = responder.build_prompt(cdb.get_contact(other), [{"content": "привет", "id": 1}])
    assert "словечки" in prompt2 and "не шути про работу" not in prompt2
    block = responder.patterns_block(cdb.get_patterns(cid), cdb.get_patterns(cdb.GLOBAL))
    assert block.index("Общие") < block.index("Для этого человека")


def test_global_patterns_survive_contact_delete_and_toggle(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    gid = cdb.add_pattern(cdb.GLOBAL, "без «Здравствуйте»")
    cdb.delete_contact(cid)
    assert len(cdb.get_patterns(cdb.GLOBAL)) == 1
    assert cdb.toggle_pattern(cdb.GLOBAL, gid) is False
    assert cdb.get_patterns(cdb.GLOBAL, only_enabled=True) == []
    assert cdb.delete_pattern(cdb.GLOBAL, gid)


def test_global_pattern_longer_limit(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    text = "х" * 2000
    cdb.add_pattern(cdb.GLOBAL, text)
    try:
        cdb.add_pattern(cid, text)
    except ValueError:
        pass
    else:
        raise AssertionError("для контакта лимит 1500")


def test_global_patterns_trigger_enforce_pass(tmp_path, monkeypatch):
    """Даже если паттернов у контакта нет, общие проходят второй проход проверки."""
    from ai import responder

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    cdb.add_pattern(cdb.GLOBAL, "никаких эмодзи")
    prompts = []

    def fake_json(prompt, system=None, temperature=0.7):
        prompts.append((prompt, system))
        if system and system.startswith("Ты проверяешь"):
            return {"messages": ["привет"]}
        return {"messages": ["привет 😀"], "risk": "none", "reason": ""}

    monkeypatch.setattr(responder, "generate_json", fake_json)
    result = responder.generate_reply(cdb.get_contact(cid), [{"content": "хай", "id": 1}])
    assert result.parts == ["привет"]
    assert any(s and s.startswith("Ты проверяешь") for _, s in prompts)
    assert "никаких эмодзи" in prompts[0][1]


def test_rudeness_rule_is_owner_controlled():
    from ai.responder import CHECK_SYSTEM, RESPONDER_SYSTEM

    assert "ТОЛЬКО если владелец прямо разрешил" in RESPONDER_SYSTEM
    assert "не угрожай" in RESPONDER_SYSTEM and "шантаж" in CHECK_SYSTEM


# ------------------------------------------------------------------ память: последние 300 + факты отдельно


def _fill(cid, n, source="live", start=None):
    start = start or (NOW() - timedelta(days=2))
    for i in range(n):
        role = "contact" if i % 2 == 0 else "me"
        cdb.add_message(cid, role, f"сообщение {i}", start + timedelta(seconds=i), source=source)


def test_trim_keeps_last_n_and_saves_facts_first(tmp_path, monkeypatch):
    from ai import trim

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    _fill(cid, 310)
    seen = []

    def extract(contact, msgs):
        seen.append([m["content"] for m in msgs])
        return [{"category": "планы", "fact": "переезжает в марте"}]

    removed = trim.trim_contact_history(cid, keep=300, extract=extract)
    assert removed == 10 and cdb.count_messages(cid) == 300
    assert seen and seen[0][0] == "сообщение 0" and seen[0][-1] == "сообщение 9"
    assert [f["fact"] for f in cdb.get_facts_for(cid)] == ["переезжает в марте"]
    assert cdb.get_recent_messages(cid, 1)[0]["content"] == "сообщение 309"
    assert trim.trim_contact_history(cid, keep=300, extract=extract) == 0


def test_trim_is_hard_cap_even_if_extraction_fails(tmp_path, monkeypatch):
    from ai import trim

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    _fill(cid, 305)

    def broken(contact, msgs):
        raise RuntimeError("модель недоступна")

    assert trim.trim_contact_history(cid, keep=300, extract=broken) == 5
    assert cdb.count_messages(cid) == 300  # лимит жёсткий: больше 300 не бывает


def test_trim_skips_extraction_for_imported_and_already_seen(tmp_path, monkeypatch):
    from ai import trim

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    _fill(cid, 320, source="import")
    calls = []
    removed = trim.trim_contact_history(cid, keep=300, extract=lambda c, m: calls.append(m) or [])
    assert removed == 20 and calls == []  # из импорта факты уже в профиле

    cid2 = cdb.create_contact("Оля", 6)
    _fill(cid2, 305)
    last = cdb.get_recent_messages(cid2, 1)[0]["id"]
    cdb.update_contact(cid2, memory_cursor=last)  # всё уже разобрано живой памятью
    calls.clear()
    assert trim.trim_contact_history(cid2, keep=300, extract=lambda c, m: calls.append(m) or []) == 5
    assert calls == []


def test_trim_is_per_contact_and_zero_disables(tmp_path, monkeypatch):
    from ai import trim

    setup_db(tmp_path, monkeypatch)
    a, b = cdb.create_contact("А", 1), cdb.create_contact("Б", 2)
    _fill(a, 12)
    _fill(b, 12)
    assert trim.trim_contact_history(a, keep=10, extract=lambda c, m: []) == 2
    assert cdb.count_messages(a) == 10 and cdb.count_messages(b) == 12
    assert trim.trim_contact_history(b, keep=0) == 0 and cdb.count_messages(b) == 12


def test_engine_trims_after_reply(tmp_path, monkeypatch):
    engine, tr, cid = make_env(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "MAX_STORED_MESSAGES", 50)
    from ai import responder

    monkeypatch.setattr(responder, "extract_memory", lambda c, m: [{"category": "общее", "fact": "любит чай"}])
    _fill(cid, 60, start=NOW() - timedelta(days=1))

    async def scenario():
        ta.incoming(cid, "привет")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert cdb.count_messages(cid) <= 50
    assert any(f["fact"] == "любит чай" for f in cdb.get_facts_for(cid))


def test_rebuild_blocked_when_history_trimmed(tmp_path, monkeypatch):
    from ai import profile

    setup_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "MAX_STORED_MESSAGES", 300)
    cid = cdb.create_contact("Макс", 5)
    _fill(cid, 40)
    cdb.save_profile(cid, {"relationship_summary": "x"}, {"messages_total": 5000})
    try:
        profile.rebuild_for_contact(cid)
    except ValueError as exc:
        assert "экспорт" in str(exc)
    else:
        raise AssertionError("перестройка по обрезанной истории должна блокироваться")


# ------------------------------------------------------------------ миграция старой базы


def test_old_database_gets_new_columns(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    path = tmp_path / "old.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE contacts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
                "tg_chat_id TEXT UNIQUE, tg_username TEXT, bc_id TEXT, mode TEXT NOT NULL DEFAULT 'pause', "
                "owner_label TEXT, profile_json TEXT, stats_json TEXT, profile_built_at TEXT, "
                "memory_cursor BIGINT NOT NULL DEFAULT 0, last_owner_activity_at TEXT, created_at TEXT NOT NULL)")
    con.execute("CREATE TABLE contact_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, contact_id BIGINT NOT NULL, "
                "role TEXT NOT NULL, content TEXT NOT NULL, sent_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'live', "
                "tg_message_id BIGINT, content_hash TEXT NOT NULL)")
    con.execute("INSERT INTO contacts(name,created_at) VALUES('Старый','2026-01-01')")
    con.commit()
    con.close()
    db.init_db()
    db.init_db()  # повторный запуск безопасен
    con = sqlite3.connect(path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(contacts)")}
    mcols = {r[1] for r in con.execute("PRAGMA table_info(contact_messages)")}
    con.close()
    assert "max_replies_per_hour" in cols
    assert {"media_kind", "media_file_id", "media_duration"} <= mcols
    assert cdb.get_contact(1)["name"] == "Старый"


# ------------------------------------------------------------------ голосовые и кружки


class MediaTransport(FakeTransport):
    def __init__(self, fail_download=False):
        super().__init__()
        self.downloads, self.fail_download = [], fail_download

    async def download_file(self, file_id):
        if self.fail_download:
            raise RuntimeError("скачать не вышло")
        self.downloads.append(file_id)
        return b"audio-bytes"


def media_env(tmp_path, monkeypatch, transcript="привет, ты сегодня придёшь на пару?", result=None,
              fail_download=False, tag="m"):
    from ai.engine import AutoReplyEngine
    from ai.responder import ReplyResult

    engine, _, cid = make_env(tmp_path, monkeypatch, tag=tag)
    monkeypatch.setattr(config, "VOICE_LISTEN_JITTER", 0.0)
    monkeypatch.setattr(config, "VOICE_LISTEN_MAX_SECONDS", 1200)
    monkeypatch.setattr(config, "VOICE_MAX_SECONDS", 600)
    transport = MediaTransport(fail_download)
    sleeps, transcribed = [], []

    async def rec_sleep(seconds):
        sleeps.append(seconds)
        await asyncio.sleep(0)

    def fake_transcribe(data, kind):
        transcribed.append((data, kind))
        return transcript

    def generate(contact, incoming):
        generate.seen = [m["content"] for m in incoming]
        return result or ReplyResult(parts=["да, буду"], risk="none")

    engine = AutoReplyEngine(transport, generate=generate, sleep=rec_sleep, transcribe_fn=fake_transcribe)
    return engine, transport, cid, sleeps, transcribed, generate


def add_voice(cid, seconds_ago, duration, kind="voice", file_id="F1"):
    label = "[голосовое сообщение]" if kind == "voice" else "[видеокружок]"
    cdb.add_message(
        cid, "contact", label, NOW() - timedelta(seconds=seconds_ago), source="live",
        tg_message_id=7, media={"kind": kind, "file_id": file_id, "duration": duration},
    )


def run_once(engine, cid):
    async def scenario():
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())


def test_voice_is_transcribed_and_reply_waits_for_duration(tmp_path, monkeypatch):
    engine, tr, cid, sleeps, transcribed, generate = media_env(tmp_path, monkeypatch)
    add_voice(cid, seconds_ago=2, duration=40)
    run_once(engine, cid)
    assert transcribed == [(b"audio-bytes", "voice")] and tr.downloads == ["F1"]
    assert sent(tr) == ["да, буду"]
    assert any(37.0 <= s <= 40.0 for s in sleeps), sleeps  # ждём остаток длительности
    assert "ты сегодня придёшь на пару" in generate.seen[0]
    stored = [m for m in cdb.get_all_messages(cid) if m["role"] == "contact"][0]["content"]
    assert stored.startswith("[голосовое сообщение]\n") and "придёшь" in stored


def test_no_extra_wait_if_voice_already_over(tmp_path, monkeypatch):
    engine, tr, cid, sleeps, _, _ = media_env(tmp_path, monkeypatch, tag="late")
    add_voice(cid, seconds_ago=120, duration=30)
    run_once(engine, cid)
    assert sent(tr) == ["да, буду"] and max(sleeps) < 1.0


def test_two_voices_are_listened_in_sequence(tmp_path, monkeypatch):
    engine, tr, cid, sleeps, _, _ = media_env(tmp_path, monkeypatch, tag="two")
    add_voice(cid, seconds_ago=10, duration=30, file_id="A")
    add_voice(cid, seconds_ago=9, duration=30, file_id="B")
    contact = cdb.get_contact(cid)
    wait = engine._listen_remaining(cdb.get_unanswered(cid))
    assert 49.0 <= wait <= 51.0  # 10с назад + 30 + 30 = ещё ~50с
    assert contact is not None


def test_video_note_uses_video_kind_and_label(tmp_path, monkeypatch):
    engine, tr, cid, _, transcribed, _ = media_env(tmp_path, monkeypatch, transcript="смотри, что у меня", tag="vn")
    add_voice(cid, seconds_ago=60, duration=12, kind="video_note", file_id="V")
    run_once(engine, cid)
    assert transcribed[0][1] == "video_note"
    assert cdb.get_all_messages(cid)[0]["content"].startswith("[видеокружок]\n")


def test_voice_without_context_is_still_answered(tmp_path, monkeypatch):
    from ai.responder import ReplyResult

    result = ReplyResult(parts=["ага"], risk="none", enough_context=False)
    engine, tr, cid, sleeps, _, _ = media_env(tmp_path, monkeypatch, transcript="(без слов: показывает руку)",
                                              result=result, tag="noctx")
    add_voice(cid, seconds_ago=1, duration=20, kind="video_note")
    run_once(engine, cid)
    assert sent(tr) == ["ага"] and not tr.notified  # владельцу не пишем, отвечаем сами


def test_enough_context_flag_is_ignored_for_plain_text(tmp_path, monkeypatch):
    from ai.responder import ReplyResult

    engine, tr, cid = make_env(tmp_path, monkeypatch, result=ReplyResult(parts=["ок"], risk="none", enough_context=False))

    async def scenario():
        ta.incoming(cid, "ну что?")
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert sent(tr) == ["ок"]


def test_transcription_failure_goes_to_owner(tmp_path, monkeypatch):
    engine, tr, cid, _, _, _ = media_env(tmp_path, monkeypatch, fail_download=True, tag="fail")
    add_voice(cid, seconds_ago=5, duration=10)
    run_once(engine, cid)
    assert sent(tr) == [] and "не удалось расшифровать" in tr.notified[0]["reason"]


def test_too_long_voice_is_not_transcribed(tmp_path, monkeypatch):
    engine, tr, cid, _, transcribed, _ = media_env(tmp_path, monkeypatch, tag="long")
    add_voice(cid, seconds_ago=5, duration=3000)
    run_once(engine, cid)
    assert transcribed == [] and sent(tr) == [] and "слишком длинное" in tr.notified[0]["reason"]


def test_voice_on_hard_topic_is_answered_without_handoff(tmp_path, monkeypatch):
    from ai.responder import ReplyResult

    result = ReplyResult(parts=["ок, гляну"], risk="complex", reason="деньги")
    engine, tr, cid, _, _, _ = media_env(tmp_path, monkeypatch, transcript="мне нужно срочно перевести деньги",
                                         result=result, tag="hard")
    add_voice(cid, seconds_ago=60, duration=12)
    run_once(engine, cid)
    assert sent(tr) == ["ок, гляну"] and not tr.notified  # запреты на темы для голосовых/кружков сняты


def test_voice_still_handed_off_if_reply_leaks_ai(tmp_path, monkeypatch):
    from ai.responder import ReplyResult

    result = ReplyResult(parts=["я бот"], risk="critical", reason="в ответе проскочило упоминание ИИ/бота")
    engine, tr, cid, _, _, _ = media_env(tmp_path, monkeypatch, result=result, tag="leak")
    add_voice(cid, seconds_ago=60, duration=12)
    run_once(engine, cid)
    assert sent(tr) == [] and tr.notified


def test_parse_result_reads_enough_context():
    from ai.responder import parse_result

    assert parse_result({"messages": ["ок"]}).enough_context is True
    assert parse_result({"messages": ["ок"], "enough_context": False}).enough_context is False
    assert parse_result({"messages": ["ок"], "enough_context": "false"}).enough_context is False


def test_transcribe_labels():
    from ai import transcribe
    from ai.engine import is_placeholder

    text = transcribe.labeled("voice", "привет")
    assert text == "[голосовое сообщение]\nпривет" and not is_placeholder(text)
    assert "не распознана" in transcribe.labeled("video_note", "  ")
    try:
        transcribe.transcribe_media(b"x", "photo")
    except ValueError:
        pass
    else:
        raise AssertionError


# ------------------------------------------------------------------ Telegram-адаптер


def test_business_voice_saved_with_media_info(tmp_path, monkeypatch):
    import test_business as tb
    from telegram_integration import business

    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 555, "max", mode="auto")
    cdb.update_contact(cid, bc_id="bc1")
    bot = tb.FakeBot()
    ctx = tb.make_context(bot)
    voice = SimpleNamespace(file_id="AgAD", duration=17, file_size=40_000, mime_type="audio/ogg")
    msg = tb.make_msg(text=None, voice=voice)
    asyncio.run(business.handle_business_message(msg, ctx))
    saved = cdb.get_recent_messages(cid, 5)[-1]
    assert saved["content"] == "[голосовое сообщение]"
    assert (saved["media_kind"], saved["media_file_id"], saved["media_duration"]) == ("voice", "AgAD", 17)
    assert ctx.application.bot_data["engine"].contact_calls == [cid]


def test_business_oversized_media_has_no_download_info():
    from telegram_integration import business

    big = SimpleNamespace(file_id="X", duration=30, file_size=25 * 1024 * 1024)
    assert business.media_info(SimpleNamespace(voice=big, video_note=None)) is None
    ok = SimpleNamespace(file_id="Y", duration=5, file_size=1000)
    assert business.media_info(SimpleNamespace(voice=None, video_note=ok))["kind"] == "video_note"
    assert business.media_info(SimpleNamespace(voice=None, video_note=None)) is None


def test_transport_downloads_file():
    import test_business as tb
    from telegram_integration import business

    class Bot(tb.FakeBot):
        async def get_file(self, file_id):
            async def dl():
                return bytearray(b"ogg-data")

            return SimpleNamespace(download_as_bytearray=dl)

    data = asyncio.run(business.TelegramTransport(Bot()).download_file("F"))
    assert data == b"ogg-data"


# ------------------------------------------------------------------ время игнора контакта


def ignore_env(tmp_path, monkeypatch, delay, tag="ig"):
    engine, tr, cid = make_env(tmp_path, monkeypatch, tag=tag)
    sleeps = []

    async def rec_sleep(seconds):
        sleeps.append(seconds)
        await asyncio.sleep(0)

    engine.sleep = rec_sleep
    cdb.update_contact(cid, read_delay_seconds=delay)
    return engine, tr, cid, sleeps


def run_incoming(engine, cid, text="как дела?", seconds_ago=0):
    async def scenario():
        ta.incoming(cid, text, offset=-seconds_ago, tg_id=42)
        engine.on_contact_message(cid)
        await drain(engine)

    asyncio.run(scenario())


def test_ignore_delay_waits_from_first_message(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, 600)
    run_incoming(engine, cid, seconds_ago=100)
    assert sent(tr) == ["привет!", "как ты?"]
    assert any(498.0 <= s <= 500.0 for s in sleeps), sleeps  # 600 − 100 уже прошедших
    assert tr.events[0] == ("read", 42)  # «прочитала» после ожидания, не раньше


def test_ignore_delay_not_added_when_already_elapsed(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, 30, tag="el")
    run_incoming(engine, cid, seconds_ago=300)
    assert sent(tr) == ["привет!", "как ты?"] and max(sleeps) < 5.0


def test_ignore_delay_replaces_humanized_read_pause(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REPLY_DELAY_MIN", 4.0)
    monkeypatch.setattr(config, "REPLY_DELAY_MAX", 45.0)
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, 5, tag="rp")
    monkeypatch.setattr(config, "REPLY_DELAY_MIN", 4.0)
    monkeypatch.setattr(config, "REPLY_DELAY_MAX", 45.0)
    run_incoming(engine, cid, seconds_ago=60)
    assert not any(4.0 <= s <= 45.0 for s in sleeps), sleeps


def test_no_ignore_delay_keeps_old_behaviour(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, None, tag="old")
    monkeypatch.setattr(config, "REPLY_DELAY_MIN", 4.0)
    monkeypatch.setattr(config, "REPLY_DELAY_MAX", 45.0)
    run_incoming(engine, cid, seconds_ago=1)
    assert sent(tr) == ["привет!", "как ты?"] and any(4.0 <= s <= 45.0 for s in sleeps)


def test_hard_topic_handed_off_without_waiting(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, 9000, tag="hd")
    run_incoming(engine, cid, text="переведи мне деньги", seconds_ago=1)
    assert sent(tr) == [] and tr.notified and max(sleeps) < 5.0


def test_pause_during_ignore_wait_sends_nothing(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, 3600, tag="ps")
    original = engine.sleep

    async def pausing_sleep(seconds):
        if seconds > 1000:
            cdb.set_mode(cid, "pause")
        await original(seconds)

    engine.sleep = pausing_sleep
    run_incoming(engine, cid, seconds_ago=1)
    assert sent(tr) == [] and tr.events == []


def test_go_now_skips_ignore_delay_once(tmp_path, monkeypatch):
    engine, tr, cid, sleeps = ignore_env(tmp_path, monkeypatch, 9000, tag="go")
    ta.incoming(cid, "ты тут?", offset=-5, tg_id=9)

    async def scenario():
        assert engine.start_now(cid)
        await drain(engine)

    asyncio.run(scenario())
    assert sent(tr) == ["привет!", "как ты?"] and max(sleeps) < 5.0
    assert engine.state(cid).immediate is False


def test_ignore_delay_validation_and_format(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    cid = cdb.create_contact("Макс", 5)
    for bad in (0, -1, 86401):
        try:
            cdb.update_contact(cid, read_delay_seconds=bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    cdb.update_contact(cid, read_delay_seconds=9000)
    assert cdb.get_contact(cid)["read_delay_seconds"] == 9000
    cdb.update_contact(cid, read_delay_seconds=None)
    assert cdb.get_contact(cid)["read_delay_seconds"] is None
    assert [cdb.format_delay(n) for n in cdb.READ_DELAY_PRESETS] == [
        "5 сек", "30 сек", "1 мин", "7 мин", "10 мин", "13 мин", "27 мин", "52 мин", "1 ч",
        "1 ч 47 мин", "2 ч 17 мин", "2.5 ч",
    ]
