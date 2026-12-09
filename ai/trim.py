"""Обрезка истории: хранится только MAX_STORED_MESSAGES последних сообщений контакта.

Перед удалением из старых сообщений вытаскиваются важные факты (они лежат отдельно и не удаляются).
Лимит жёсткий: если модель недоступна и факты вытащить не вышло, старые сообщения всё равно удаляются
(в лог пишется предупреждение) — в базе никогда не бывает больше лимита сообщений на контакт.
"""
import logging

import config
from memory import contacts_db as cdb

log = logging.getLogger("trim")

CHUNK = 80


def save_facts(contact_id: int, facts: list[dict]) -> int:
    added = 0
    for item in facts[:8]:
        try:
            if cdb.add_fact(
                contact_id, str(item.get("category", "общее"))[:80], str(item["fact"])[:1000], "auto"
            ):
                added += 1
        except (ValueError, KeyError):
            continue
    return added


def trim_contact_history(contact_id: int, keep: int | None = None, extract=None) -> int:
    """Синхронная (вызывать через asyncio.to_thread). Возвращает число удалённых сообщений."""
    keep = config.MAX_STORED_MESSAGES if keep is None else int(keep)
    if keep <= 0:
        return 0
    overflow = cdb.get_overflow_messages(contact_id, keep)
    if not overflow:
        return 0
    contact = cdb.get_contact(contact_id)
    if not contact:
        return 0
    cursor = int(contact.get("memory_cursor") or 0)
    # Импортированное уже разобрано при построении профиля; живые после курсора — ещё нет.
    unseen = [m for m in overflow if m["source"] != "import" and m["id"] > cursor]
    if unseen:
        if extract is None:
            from ai.responder import extract_memory as extract
        try:
            for start in range(0, len(unseen), CHUNK):
                save_facts(contact_id, extract(contact, unseen[start : start + CHUNK]))
        except Exception:  # noqa: BLE001
            log.warning(
                "Не удалось выделить факты перед обрезкой истории (контакт %s): "
                "старые сообщения всё равно удаляются, лимит жёсткий",
                contact_id,
                exc_info=True,
            )
    return cdb.delete_messages(contact_id, [m["id"] for m in overflow])
