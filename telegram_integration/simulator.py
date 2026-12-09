"""Симулятор: владелец переписывается с ботом так, будто она — выбранный контакт, и видит ответы.

Ничего не уходит настоящим людям и не пишется в историю/память контакта (переписка симулятора живёт
только в user_data до /stopsim или перезапуска бота). Ответ приходит сразу: без дебаунса, паузы
«прочитала», «печатает…» и задержек между частями. Генерация использует тот же профиль, память,
паттерны и контекст, что и настоящий автоответ.
"""
import asyncio
import logging

from ai import responder
from memory import contacts_db as cdb
from security.filters import CATEGORY_LABELS, classify_message, should_handoff
from telegram_integration import stoppable

log = logging.getLogger("simulator")

KEY = "sim"
MAX_SIM_HISTORY = 60


def active(context) -> dict | None:
    return context.user_data.get(KEY)


def begin(context, contact: dict):
    context.user_data.pop("await", None)
    context.user_data[KEY] = {"contact_id": contact["id"], "history": []}


def end(context) -> dict | None:
    return context.user_data.pop(KEY, None)


def intro_text(contact: dict) -> str:
    return (
        f"🎭 Симулятор: {contact['name']}\n\n"
        f"Пиши сообщения так, как написал(а) бы {contact['name']}, — я отвечу сразу, как ответила бы в настоящем чате "
        "(профиль, память, паттерны и последние сообщения учитываются).\n\n"
        "Ничего не отправляется человеку и не запоминается. Закончить: /stopsim"
    )


def _note(text: str, contact: dict, result) -> str | None:
    """Пояснение, что бы сделал настоящий автоответ (в симуляторе черновик показываем всегда)."""
    category = classify_message(text)
    if should_handoff(category, contact["mode"]):
        label = CATEGORY_LABELS.get(category, category)
        return f"ℹ️ В настоящем чате я бы это не отправила, а передала тебе ({label}). Выше — как бы ответила."
    if result.risk != "none":
        why = f": {result.reason}" if result.reason else ""
        return f"ℹ️ В настоящем чате модель сочла это сложным{why} — в режиме «{cdb.MODE_LABELS[contact['mode']]}» ответ мог уйти тебе."
    return None


async def handle_text(update, context, generate=None) -> bool:
    """Если симулятор включён — отвечает на сообщение и возвращает True."""
    sim = active(context)
    if not sim:
        return False
    message = update.message
    text = (message.text or "").strip()
    if not text:
        return True
    contact = await asyncio.to_thread(cdb.get_contact, sim["contact_id"])
    if not contact:
        end(context)
        await message.reply_text("Этот контакт удалён — симулятор выключила.")
        return True

    generate = generate or responder.generate_reply
    history: list[dict] = sim["history"]
    history.append({"role": "contact", "content": text, "sent_at": cdb.ts()})
    incoming = [{"id": 0, "role": "contact", "content": text, "sent_at": history[-1]["sent_at"]}]

    result = await stoppable.run(
        context, "ответ симулятора", asyncio.to_thread(generate, contact, incoming, history)
    )
    if result is None:  # остановлено через /stop
        history.pop()
        return True
    if result.error:
        history.pop()
        await message.reply_text(f"⚠️ Модель не ответила: {result.error}\nПопробуй ещё раз.")
        return True

    for part in result.parts:  # сразу, без «печатает…» и пауз
        history.append({"role": "me", "content": part, "sent_at": cdb.ts()})
        await message.reply_text(part)
    del history[:-MAX_SIM_HISTORY]
    note = _note(text, contact, result)
    if note:
        await message.reply_text(note)
    return True
