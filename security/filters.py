SENSITIVE_GROUPS = {
    "intimacy": ["секс", "интим", "нюдс", "голые фото", "18+", "обнаж"],
    "money": ["деньги", "перевести", "зарплата", "оплатить", "долг", "евро"],
    "meeting": ["встретимся", "встретиться", "приезжай", "прилетай", "съедемся", "жить вместе"],
    "relationship": ["расставание", "расстаёмся", "расстаемся", "любишь меня", "отношения", "жениться", "поженимся", "свадьба", "предложение"],
    "health_safety": ["беремен", "таблетк", "диагноз", "аутизм", "врач", "больно", "угрож", "опасно"],
}


def classify_message(message: str) -> str:
    lowered = message.casefold()
    for category, keywords in SENSITIVE_GROUPS.items():
        if any(word in lowered for word in keywords):
            return category
    return "normal"
