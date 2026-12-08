import os
import sqlite3
from pathlib import Path

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
SQLITE_PATH = ROOT / "data" / "memory.db"

load_dotenv(ROOT / ".env")

DATABASE_URL = os.getenv("DATABASE_URL_UNPOOLED", "").strip()

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL_UNPOOLED отсутствует в .env")

if not SQLITE_PATH.exists():
    raise FileNotFoundError(f"Не найдена SQLite база: {SQLITE_PATH}")

# Создаём целевую схему, используя прямое подключение.
os.environ["DATABASE_URL"] = DATABASE_URL

from memory.database import init_db

init_db()

source = sqlite3.connect(SQLITE_PATH)
source.row_factory = sqlite3.Row

tables = ("messages", "facts", "drafts")

try:
    data = {}
    for table in tables:
        data[table] = [
            dict(row)
            for row in source.execute(f"SELECT * FROM {table}").fetchall()
        ]
finally:
    source.close()

print("=== SQLITE SOURCE ===")
for table in tables:
    print(f"{table}: {len(data[table])} rows")

with psycopg.connect(DATABASE_URL) as target:
    # Не допускаем случайного смешивания старых и новых данных.
    existing = {}
    for table in tables:
        existing[table] = target.execute(
            f"SELECT COUNT(*) FROM {table}"
        ).fetchone()[0]

    if any(existing.values()):
        raise RuntimeError(
            "В Neon уже есть записи. Миграция остановлена без изменений. "
            f"Состояние таблиц: {existing}"
        )

    with target.transaction():
        for row in data["messages"]:
            target.execute(
                """
                INSERT INTO messages
                    (id, chat_id, role, content, created_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    row["id"], row["chat_id"], row["role"],
                    row["content"], row["created_at"],
                ),
            )

        for row in data["facts"]:
            target.execute(
                """
                INSERT INTO facts
                    (id, category, fact, created_at)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    row["id"], row["category"],
                    row["fact"], row["created_at"],
                ),
            )

        for row in data["drafts"]:
            target.execute(
                """
                INSERT INTO drafts
                    (id, chat_id, incoming, draft, status,
                     created_at, resolved_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    row["id"], row["chat_id"], row["incoming"],
                    row["draft"], row["status"], row["created_at"],
                    row.get("resolved_at"),
                ),
            )

        # Синхронизируем последовательности ID после переноса.
        for table in tables:
            target.execute(
                """
                SELECT setval(
                    pg_get_serial_sequence(%s, 'id'),
                    GREATEST(COALESCE(MAX(id), 1), 1),
                    COUNT(*) > 0
                )
                FROM """ + table,
                (table,),
            )

    print("\n=== NEON VERIFICATION ===")
    for table in tables:
        count = target.execute(
            f"SELECT COUNT(*) FROM {table}"
        ).fetchone()[0]
        expected = len(data[table])
        print(f"{table}: {count}/{expected}")

        if count != expected:
            raise RuntimeError(
                f"Количество записей не совпадает в таблице {table}"
            )

print("\nМиграция завершена. SQLite оставлена без изменений.")
