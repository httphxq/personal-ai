from security.filters import classify_message
import memory.database as db


def test_normal_message():
    assert classify_message("Привет, как дела?") == "normal"


def test_money_requires_review():
    assert classify_message("Можешь перевести деньги?") == "money"


def test_intimacy_requires_review():
    assert classify_message("Пришли интимное фото") == "intimacy"


def test_meeting_requires_review():
    assert classify_message("Давай съедемся") == "meeting"


def test_relationship_requires_review():
    assert classify_message("Ты хочешь жениться?") == "relationship"


def setup_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.init_db()


def test_approve_draft_only_once(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    db.save_message("chat-a", "user", "Привет")
    draft_id = db.save_draft("chat-a", "Привет", "Привет! Как дела?")
    assert db.resolve_draft(draft_id, "approved")["result"] == "resolved"
    assert db.resolve_draft(draft_id, "approved")["result"] == "already_resolved"
    assert len(db.get_messages("chat-a")) == 2


def test_rejected_draft_not_saved_to_history(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    db.save_message("chat-a", "user", "Входящее")
    draft_id = db.save_draft("chat-a", "Входящее", "Ответ")
    assert db.resolve_draft(draft_id, "rejected")["result"] == "resolved"
    messages = db.get_messages("chat-a")
    assert len(messages) == 1
    assert messages[0]["role"] == "user"


def test_edit_only_pending_draft(tmp_path, monkeypatch):
    setup_db(tmp_path, monkeypatch)
    db.save_message("chat-a", "user", "Входящее")
    draft_id = db.save_draft("chat-a", "Входящее", "Старый")
    assert db.update_draft(draft_id, "Новый")
    db.resolve_draft(draft_id, "approved")
    assert not db.update_draft(draft_id, "Поздний")
    assert db.get_messages("chat-a")[-1]["content"] == "Новый"



def test_extract_remember_fact():
    from ai.agent import extract_remember_fact

    assert extract_remember_fact(
        "Запомни: мой кодовый цвет — midnight violet"
    ) == "мой кодовый цвет — midnight violet"

    assert extract_remember_fact(
        "Привет, как дела?"
    ) is None
