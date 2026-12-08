from memory.database import get_messages, get_facts


def get_context(chat_id, limit=20):
    facts = get_facts()
    messages = get_messages(chat_id, limit)
    fact_text = "\n".join(f"- [{f['category']}] {f['fact']}" for f in facts) or "- Пока нет подтверждённых фактов"
    history = []
    for item in messages:
        speaker = "Собеседник" if item["role"] == "user" else "Ответ, подтверждённый пользователем"
        history.append(f"{speaker}: {item['content']}")
    history_text = "\n".join(history) or "История пока пуста"
    return f"ПОДТВЕРЖДЁННЫЕ ФАКТЫ:\n{fact_text}\n\nИСТОРИЯ:\n{history_text}"
