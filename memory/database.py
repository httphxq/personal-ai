import sqlite3
from pathlib import Path
from datetime import datetime, timezone

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "memory.db"


def get_connection():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    return con


def now():
    return datetime.now(timezone.utc).isoformat()


def init_db():
    with get_connection() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('user','assistant')),
            content TEXT NOT NULL, created_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL, fact TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(category, fact))""")
        con.execute("""CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL, incoming TEXT NOT NULL, draft TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL)""")
        columns = {r["name"] for r in con.execute("PRAGMA table_info(drafts)")}
        if "resolved_at" not in columns:
            con.execute("ALTER TABLE drafts ADD COLUMN resolved_at TEXT")
        con.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_id_id ON messages(chat_id,id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_drafts_status_id ON drafts(status,id)")


def save_message(chat_id, role, content):
    if role not in {"user", "assistant"}:
        raise ValueError("Недопустимая роль сообщения")
    with get_connection() as con:
        con.execute("INSERT INTO messages(chat_id,role,content,created_at) VALUES(?,?,?,?)",
                    (str(chat_id), role, str(content), now()))


def get_messages(chat_id, limit=20):
    limit = max(1, min(int(limit), 200))
    with get_connection() as con:
        rows = con.execute("SELECT role,content,created_at FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                           (str(chat_id), limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def save_fact(category, fact):
    category, fact = str(category).strip(), str(fact).strip()
    if not category or not fact:
        raise ValueError("Категория и факт обязательны")
    if len(category) > 80 or len(fact) > 1000:
        raise ValueError("Категория или факт слишком длинные")
    with get_connection() as con:
        con.execute("INSERT OR IGNORE INTO facts(category,fact,created_at) VALUES(?,?,?)",
                    (category, fact, now()))


def get_facts():
    with get_connection() as con:
        rows = con.execute("SELECT id,category,fact,created_at FROM facts ORDER BY category,id").fetchall()
    return [dict(r) for r in rows]


def delete_fact(fact_id):
    with get_connection() as con:
        cur = con.execute("DELETE FROM facts WHERE id=?", (int(fact_id),))
    return cur.rowcount > 0


def save_draft(chat_id, incoming, draft):
    with get_connection() as con:
        cur = con.execute("INSERT INTO drafts(chat_id,incoming,draft,status,created_at) VALUES(?,?,?,'pending',?)",
                          (str(chat_id), str(incoming), str(draft), now()))
        return cur.lastrowid


def get_drafts(limit=50, status=None):
    limit = max(1, min(int(limit), 200))
    with get_connection() as con:
        if status:
            rows = con.execute("SELECT * FROM drafts WHERE status=? ORDER BY id DESC LIMIT ?",
                               (status, limit)).fetchall()
        else:
            rows = con.execute("SELECT * FROM drafts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def update_draft(draft_id, draft_text):
    draft_text = str(draft_text).strip()
    if not draft_text:
        raise ValueError("Текст черновика не может быть пустым")
    with get_connection() as con:
        cur = con.execute("UPDATE drafts SET draft=? WHERE id=? AND status='pending'",
                          (draft_text, int(draft_id)))
    return cur.rowcount == 1


def resolve_draft(draft_id, status):
    if status not in {"approved", "rejected"}:
        raise ValueError("Недопустимый статус")
    timestamp = now()
    with get_connection() as con:
        row = con.execute("SELECT * FROM drafts WHERE id=?", (int(draft_id),)).fetchone()
        if not row:
            return {"result": "not_found", "draft": None}
        cur = con.execute("UPDATE drafts SET status=?,resolved_at=? WHERE id=? AND status='pending'",
                          (status, timestamp, int(draft_id)))
        if cur.rowcount != 1:
            return {"result": "already_resolved", "draft": dict(row)}
        if status == "approved":
            con.execute("INSERT INTO messages(chat_id,role,content,created_at) VALUES(?,?,?,?)",
                        (row["chat_id"], "user", row["incoming"], timestamp))
            con.execute("INSERT INTO messages(chat_id,role,content,created_at) VALUES(?,?,?,?)",
                        (row["chat_id"], "assistant", row["draft"], timestamp))
        return {"result": "resolved", "draft": dict(row)}
