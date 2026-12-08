"""CLI для контактов: импорт больших экспортов (больше 20 МБ), список, профиль, режимы.

Примеры:
  python manage_contacts.py import ~/Downloads/ChatExport.zip --name "Влад"
  python manage_contacts.py list
  python manage_contacts.py rebuild 3
  python manage_contacts.py mode 3 careful
  python manage_contacts.py pattern 3 "не используй эмодзи"
"""
import argparse
import sys
from pathlib import Path

import config
from memory import contacts_db as cdb
from memory.database import init_db


def cmd_import(args):
    from ai import profile as profile_ai
    from importer.telegram_html import ImportError_, parse_export, to_db_items

    path = Path(args.path).expanduser()
    if not path.exists():
        sys.exit(f"Файл не найден: {path}")
    try:
        parsed = parse_export(path.name, path.read_bytes(), args.me)
    except ImportError_ as exc:
        sys.exit(f"Ошибка: {exc}")
    if parsed.owner_name is None:
        sys.exit(
            "Не удалось определить, кто из участников — ты. Участники: "
            + ", ".join(parsed.senders)
            + '\nУкажи себя: --me "Твоё имя из экспорта"'
        )
    name = (args.name or parsed.contact_name or parsed.title).strip()
    existing = cdb.find_contacts_by_name(name)
    contact_id = existing[0]["id"] if existing else cdb.create_contact(name, mode="pause")
    cdb.update_contact(contact_id, owner_label=parsed.owner_name)
    added = cdb.add_messages_bulk(contact_id, to_db_items(parsed), "import")
    print(f"Контакт #{contact_id} «{name}»: новых сообщений {added} из {len(parsed.messages)}.")
    print(f"Собеседник: {parsed.contact_name} · ты: {parsed.owner_name}")
    if args.no_profile:
        return
    print("Строю профиль…")
    result = profile_ai.rebuild_for_contact(contact_id)
    from ai.trim import trim_contact_history

    trimmed = trim_contact_history(contact_id)
    if trimmed:
        print(f"Старые сообщения ({trimmed}) удалены, оставлены последние {config.MAX_STORED_MESSAGES}.")
    print(f"Готово. Фактов в памяти: {result['facts_added']}. Режим: пауза (включи: mode {contact_id} careful).")


def cmd_list(_args):
    for c in cdb.list_contacts():
        print(
            f"#{c['id']:<3} {cdb.MODE_LABELS[c['mode']]:<16} {c['name']:<24} "
            f"сообщений: {cdb.count_messages(c['id']):<6} чат: {'да' if c['tg_chat_id'] else 'нет'}"
        )


def cmd_rebuild(args):
    from ai import profile as profile_ai

    result = profile_ai.rebuild_for_contact(args.id)
    print(f"Профиль обновлён. Фактов: {result['facts_added']}")


def cmd_profile(args):
    from ai import profile as profile_ai

    contact = cdb.get_contact(args.id)
    if not contact:
        sys.exit("Контакт не найден")
    print(profile_ai.render_profile(cdb.get_profile(contact), cdb.get_stats(contact)))


def cmd_mode(args):
    cdb.set_mode(args.id, args.mode)
    print("Готово.")


def cmd_pattern(args):
    cdb.add_pattern(args.id, " ".join(args.text))
    print("Паттерн добавлен.")


def main():
    init_db()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("import", help="импорт HTML/ZIP экспорта переписки")
    p.add_argument("path")
    p.add_argument("--name", help="имя контакта (по умолчанию — из экспорта)")
    p.add_argument("--me", help="как ты подписана в экспорте (если не определилось)")
    p.add_argument("--no-profile", action="store_true", help="только загрузить сообщения")
    p.set_defaults(func=cmd_import)

    sub.add_parser("list", help="список контактов").set_defaults(func=cmd_list)

    p = sub.add_parser("rebuild", help="перестроить профиль")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_rebuild)

    p = sub.add_parser("profile", help="показать профиль")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_profile)

    p = sub.add_parser("mode", help="режим: auto | careful | pause")
    p.add_argument("id", type=int)
    p.add_argument("mode", choices=cdb.MODES)
    p.set_defaults(func=cmd_mode)

    p = sub.add_parser("pattern", help="добавить паттерн контакту")
    p.add_argument("id", type=int)
    p.add_argument("text", nargs="+")
    p.set_defaults(func=cmd_pattern)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
