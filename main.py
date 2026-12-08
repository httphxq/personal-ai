from memory.database import init_db
from ai.agent import process_message


def main():
    init_db()
    chat_id = "local_test"
    print("PERSONAL AI — локальный режим. Введи exit для выхода.")
    while True:
        message = input("\nВходящее сообщение: ").strip()
        if message.lower() == "exit":
            break
        if not message:
            continue
        try:
            result = process_message(chat_id, message)
            if result["status"] == "needs_review":
                print(f"\nТРЕБУЕТСЯ ТВОЁ РЕШЕНИЕ: {result['category']} — {result['reason']}")
            else:
                print(f"\nЧЕРНОВИК №{result['draft_id']}:\n{result['draft']}")
                print("\nЧерновик сохранён отдельно. В историю как отправленный ответ не записан.")
        except Exception as exc:
            print(f"\nОШИБКА: {exc}")


if __name__ == "__main__":
    main()
