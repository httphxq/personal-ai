from memory.database import init_db, save_fact, get_facts, delete_fact


def main():
    init_db()
    while True:
        print("\n1 Добавить факт | 2 Показать факты | 3 Удалить факт | 4 Выход")
        choice = input("> ").strip()
        if choice == "1":
            try:
                save_fact(input("Категория: "), input("Факт: "))
                print("Сохранено.")
            except ValueError as exc:
                print(exc)
        elif choice == "2":
            facts = get_facts()
            for fact in facts:
                print(f"ID {fact['id']} | {fact['category']} | {fact['fact']}")
            if not facts:
                print("Память пуста.")
        elif choice == "3":
            raw = input("ID: ").strip()
            if raw.isdigit() and delete_fact(int(raw)):
                print("Удалено.")
            else:
                print("Не найдено.")
        elif choice == "4":
            break
        else:
            print("Неизвестная команда.")


if __name__ == "__main__":
    main()
