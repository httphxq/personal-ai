"""Панель владельца в личке с ботом: контакты, режимы, паттерны, память, импорт переписки, передачи."""
import asyncio
import logging
import re
import secrets

import config

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from ai import profile as profile_ai
from ai.engine import AutoReplyEngine
from config import ADMIN_TELEGRAM_ID
from importer.telegram_html import ImportError_, ParsedChat, parse_export, set_owner, to_db_items
from memory import contacts_db as cdb
from telegram_integration import simulator, stoppable
from telegram_integration.business import current_bc_id, flush_pending_first, link_new_chat, split_text

log = logging.getLogger("admin")

MAX_BOT_FILE = 20 * 1024 * 1024
CALLBACK_PATTERN = r"^(ct|md|pf|rb|pt|pa|pd|pg|mm|mf|fd|cl|rv|ln|nc|ig|im|io|gp|dc|dc2|lk|go|rl|rd|nt|am|sm):"
LIMIT_PRESETS = (5, 10, 20, 40)

GLOBAL_HINT = (
    "Сюда можно описать общее для всех чатов, например:\n"
    "• мой характер: прямая, ироничная, не люблю долгих вступлений\n"
    "• когда можно грубить: только друзьям и только в шутку; с родственниками и по работе — никогда\n"
    "• словечки: «ну такое», «жесть», «ладно, го»; без «Здравствуйте»\n"
    "• чего не говорить никогда: не оправдываюсь, не обещаю конкретных дат\n"
    "Угрозы, шантаж и унижение бот не пишет ни при каких паттернах. "
    "Паттерн для конкретного человека всегда важнее общего."
)

HELP_TEXT = (
    "Я автоответчик для твоих личных чатов (через Telegram Business).\n\n"
    "Как начать:\n"
    "1. В Telegram: Настройки → Telegram Business → Чат-боты → выбери меня и нужные чаты.\n"
    "2. Пришли мне HTML-экспорт переписки (.html или .zip из Telegram Desktop). "
    "В подписи можно указать имя контакта.\n"
    "3. Я изучу вашу динамику и твою манеру, создам профиль контакта.\n"
    "4. Включи режим в /contacts.\n\n"
    "Режимы контакта:\n"
    "🤖 Автономный — отвечаю сама, передаю тебе только деньги/интим/здоровье/«ты бот?»/голосовые.\n"
    "🛡 Осторожный — на обычное отвечаю сама, всё сложное передаю тебе с черновиком.\n"
    "⏸ Пауза — ничего не отправляю.\n\n"
    "Команды:\n"
    "/contacts — контакты и режимы\n"
    "/allmemory — память обо всех: все факты единым списком, можно править текст и удалять\n"
    "/sim — симулятор: переписывайся с ботом как с контактом и смотри, что он ответит; /stopsim — закончить\n"
    "/pattern <id> <текст> — добавить паттерн контакту\n"
    "/style — общие паттерны для всех чатов (характер, когда можно грубить, словечки); /pattern 0 <текст> — добавить\n"
    "/limit <id> <число|default> — лимит автоответов в час для чата\n"
    "/delay <id> <5s|30s|1m|10m|1h|2.5h|default> — время игнора: через сколько бот прочитает сообщения контакта\n"
    "/remember <id> <факт> — добавить факт в память контакта\n"
    "/status — общий статус\n"
    "/stop — остановить мою последнюю выполняющуюся команду (автоответы не трогает)\n"
    "/pause_all, /resume_all — аварийная пауза для всех\n"
    "/sleep, /wake — отбой (никому не пишу) и подъём (сразу отвечаю всем, кто ждёт)\n"
    "/cancel — отменить ожидание ввода\n\n"
    "Паттерн — правило для конкретного человека. Пример: «не используй эмодзи». "
    "Можно «триггер => ответ»: «спрашивает про учёбу => отвечай коротко и пошути про дедлайны».\n\n"
    "Голосовые и кружки я расшифровываю, «слушаю» (не отвечаю раньше, чем они закончились) и отвечаю по смыслу; "
    "если по ним и истории не понять, что ответить, человеку не пишу, а даю знать тебе.\n"
    f"Хранится последние {config.MAX_STORED_MESSAGES} сообщений каждого контакта, важные факты — отдельно.\n\n"
    "Если ты сама пишешь в чат, я замолкаю на несколько минут и не мешаю."
)


def is_admin_user(update: Update) -> bool:
    return (
        bool(ADMIN_TELEGRAM_ID)
        and update.effective_user is not None
        and str(update.effective_user.id) == ADMIN_TELEGRAM_ID
    )


def engine_of(context: ContextTypes.DEFAULT_TYPE) -> AutoReplyEngine:
    return context.application.bot_data["engine"]


async def send_long(target_message, text: str, **kwargs):
    chunks = split_text(text)
    for i, chunk in enumerate(chunks):
        await target_message.reply_text(chunk, **(kwargs if i == len(chunks) - 1 else {}))


# ---------------------------------------------------------------- главное меню (кнопки внизу)

MENU_MEMORY = "🧠 Память обо всех"
MENU_SIM = "🎭 Симулятор"
MENU_CONTACTS = "👥 Контакты"
MENU_BUTTONS = (MENU_MEMORY, MENU_SIM, MENU_CONTACTS)


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton(MENU_MEMORY), KeyboardButton(MENU_SIM)], [KeyboardButton(MENU_CONTACTS)]],
        resize_keyboard=True,
        is_persistent=True,
    )


async def handle_menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Нажатие кнопки главного меню. True, если текст был такой кнопкой."""
    text = (update.message.text or "").strip()
    if text not in MENU_BUTTONS:
        return False
    context.user_data.pop("await", None)
    if text == MENU_MEMORY:
        await cmd_allmemory(update, context)
    elif text == MENU_SIM:
        await cmd_sim(update, context)
    else:
        await cmd_contacts(update, context)
    return True


# ---------------------------------------------------------------- карточки


def _limit_label(contact: dict) -> str:
    own = contact.get("max_replies_per_hour")
    if own:
        return f"{own} в час (для этого чата)"
    return f"{config.MAX_AUTO_REPLIES_PER_HOUR} в час (по умолчанию)"


def _delay_label(contact: dict) -> str:
    own = contact.get("read_delay_seconds")
    if own:
        return f"{cdb.format_delay(own)} (читает не раньше)"
    return "по умолчанию (как ты обычно отвечаешь)"


_COMPOUND_RE = re.compile(r"^(\d+)\s*(?:h|ч|час)\s*(\d+)\s*(?:m|min|м|мин)?$")
_DELAY_RE = re.compile(r"^(\d+(?:[.,]\d+)?)\s*(s|sec|с|сек|m|min|м|мин|h|ч|час)?$")


def parse_delay(raw: str) -> int | None:
    """«5s», «30 сек», «1m», «10м», «1h», «2.5h», «2,5 ч», «1h47m», «2ч 17мин» → секунды. None — не разобрала."""
    compound = _COMPOUND_RE.match(raw.strip().lower())
    if compound:
        return int(compound.group(1)) * 3600 + int(compound.group(2)) * 60
    match = _DELAY_RE.match(raw.strip().lower())
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    unit = (match.group(2) or "s")[0]
    factor = {"s": 1, "с": 1, "m": 60, "м": 60, "h": 3600, "ч": 3600}[unit]
    return int(round(value * factor))


def contact_card_text(contact: dict) -> str:
    n_msgs = cdb.count_messages(contact["id"])
    built = contact.get("profile_built_at")
    patterns = cdb.get_patterns(contact["id"])
    facts = cdb.get_facts_for(contact["id"])
    link = "привязан ✅" if contact.get("tg_chat_id") else "не привязан (бот не отвечает, пока чат не привязан)"
    return (
        f"👤 {contact['name']}\n"
        f"Режим: {cdb.MODE_LABELS[contact['mode']]}\n"
        f"Чат: {link}\n"
        f"Сообщений в истории: {n_msgs} (хранится до {config.MAX_STORED_MESSAGES})\n"
        f"Лимит автоответов: {_limit_label(contact)}\n"
        f"Время игнора: {_delay_label(contact)}\n"
        f"Профиль: {'построен ' + built[:10] if built else 'не построен'}\n"
        f"Паттернов: {len(patterns)} · фактов в памяти: {len(facts)}\n"
        f"ID: {contact['id']}"
    )


def contact_card_keyboard(contact: dict) -> InlineKeyboardMarkup:
    cid = contact["id"]

    def mode_button(mode: str) -> InlineKeyboardButton:
        label = cdb.MODE_LABELS[mode]
        if contact["mode"] == mode:
            label = "✅ " + label.split(" ", 1)[1]
        return InlineKeyboardButton(label, callback_data=f"md:{cid}:{mode}")

    return InlineKeyboardMarkup(
        [
            [mode_button("auto"), mode_button("careful"), mode_button("pause")],
            [InlineKeyboardButton("💬 Общаться вместо меня сейчас", callback_data=f"go:{cid}")],
            [InlineKeyboardButton("⏱ Лимит ответов в час", callback_data=f"rl:{cid}")],
            [InlineKeyboardButton("🙈 Время игнора (когда прочитает)", callback_data=f"rd:{cid}")],
            [InlineKeyboardButton(
                "🔗 Перепривязать чат" if contact.get("tg_chat_id") else "🔗 Привязать чат",
                callback_data=f"lk:{cid}",
            )],
            [
                InlineKeyboardButton("📋 Профиль", callback_data=f"pf:{cid}"),
                InlineKeyboardButton("🧠 Память", callback_data=f"mm:{cid}"),
            ],
            [
                InlineKeyboardButton("🧩 Паттерны", callback_data=f"pt:{cid}"),
                InlineKeyboardButton("🔄 Перестроить профиль", callback_data=f"rb:{cid}"),
            ],
            [
                InlineKeyboardButton("🗑 Удалить контакт", callback_data=f"dc:{cid}"),
                InlineKeyboardButton("⬅️ Контакты", callback_data="cl:0"),
            ],
        ]
    )


def contacts_list_view() -> tuple[str, InlineKeyboardMarkup]:
    contacts = cdb.list_contacts()
    paused = cdb.is_globally_paused()
    head = "Контакты" + (" · ⛔ ОБЩАЯ ПАУЗА" if paused else "") + (" · 🌙 ОТБОЙ" if cdb.is_sleeping() else "")
    night_row = [
        InlineKeyboardButton("🌙 Отбой", callback_data="nt:1"),
        InlineKeyboardButton("☀️ Подъём", callback_data="nt:0"),
    ]
    style_row = [InlineKeyboardButton("🌐 Общие паттерны (для всех чатов)", callback_data="pt:0")]
    tools_rows = [
        [InlineKeyboardButton(MENU_MEMORY, callback_data="am:p:0")],
        [InlineKeyboardButton(MENU_SIM, callback_data="sm:l")],
    ]
    if not contacts:
        return (
            head + "\n\nПока пусто. Пришли HTML-экспорт переписки (.html или .zip) — создам контакт.",
            InlineKeyboardMarkup([
                night_row,
                style_row,
                *tools_rows,
                [InlineKeyboardButton("Общая пауза" if not paused else "Снять общую паузу", callback_data=f"gp:{0 if paused else 1}")],
            ]),
        )
    rows = [
        [InlineKeyboardButton(f"{cdb.MODE_LABELS[c['mode']].split(' ')[0]} {c['name']}", callback_data=f"ct:{c['id']}")]
        for c in contacts
    ]
    rows.append(night_row)
    rows.append(style_row)
    rows.extend(tools_rows)
    rows.append(
        [InlineKeyboardButton("▶️ Снять общую паузу" if paused else "⛔ Общая пауза", callback_data=f"gp:{0 if paused else 1}")]
    )
    return head + "\n🤖 автономный · 🛡 осторожный · ⏸ пауза", InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------- команды


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    await update.message.reply_text(HELP_TEXT, reply_markup=main_menu_keyboard())


async def cmd_contacts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = await asyncio.to_thread(contacts_list_view)
    await update.message.reply_text(text, reply_markup=kb)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    contacts, paused, reviews = await asyncio.to_thread(
        lambda: (cdb.list_contacts(), cdb.is_globally_paused(), cdb.pending_reviews_count())
    )
    counts = {m: sum(1 for c in contacts if c["mode"] == m) for m in cdb.MODES}
    engine = engine_of(context)
    await update.message.reply_text(
        f"Общая пауза: {'ДА ⛔' if paused else 'нет'}\n"
        f"Отбой: {'ДА 🌙' if cdb.is_sleeping() else 'нет'}\n"
        f"Контактов: {len(contacts)} (🤖 {counts['auto']} · 🛡 {counts['careful']} · ⏸ {counts['pause']})\n"
        f"Ответов в обработке сейчас: {engine.active_count()}\n"
        f"Ждут твоего решения: {reviews}"
    )


async def cmd_pause_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cdb.set_global_pause(True)
    engine_of(context).cancel_all()
    await update.message.reply_text("⛔ Общая пауза включена. Ничего не отправляю. Снять: /resume_all")


async def cmd_resume_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cdb.set_global_pause(False)
    await update.message.reply_text("▶️ Общая пауза снята. Режимы контактов действуют как настроены.")


def _switch_night(context: ContextTypes.DEFAULT_TYPE, sleep: bool) -> str:
    engine = engine_of(context)
    if sleep:
        engine.go_to_sleep()
        return "🌙 Отбой. Никому не пишу и не читаю сообщения до подъёма."
    if not cdb.is_sleeping():
        return "☀️ Я и так не сплю."
    count = engine.wake_up()
    text = f"☀️ Подъём. Сразу читаю и отвечаю, чатов в очереди: {count}."
    if cdb.is_globally_paused():
        text += " Но включена общая пауза — сними её: /resume_all"
    return text


async def cmd_sleep(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(_switch_night(context, True))


async def cmd_wake(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(_switch_night(context, False))


async def cb_night(query, context, args):
    await query.message.reply_text(_switch_night(context, args[0] == "1"))
    text, kb = await asyncio.to_thread(contacts_list_view)
    if text != getattr(query.message, "text", None):
        try:
            await query.edit_message_text(text, reply_markup=kb)
        except Exception as exc:  # noqa: BLE001 — «message is not modified»
            log.info("список не обновлён: %s", exc)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await", None)
    await update.message.reply_text("Ок, отменила.")


def _parse_id_and_text(args: list[str]) -> tuple[int, str] | None:
    if len(args) < 2 or not args[0].isdigit():
        return None
    return int(args[0]), " ".join(args[1:]).strip()


async def cmd_pattern(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parsed = _parse_id_and_text(context.args or [])
    if not parsed:
        await update.message.reply_text("Формат: /pattern <id контакта> <текст паттерна>\nID смотри в /contacts.")
        return
    cid, text = parsed
    if cid != cdb.GLOBAL and not cdb.get_contact(cid):
        await update.message.reply_text("Контакт не найден.")
        return
    try:
        cdb.add_pattern(cid, text)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return
    await update.message.reply_text("Общий паттерн добавлен ✅" if cid == cdb.GLOBAL else "Паттерн добавлен ✅")


async def cmd_style(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = await asyncio.to_thread(_patterns_view, cdb.GLOBAL)
    await update.message.reply_text(text, reply_markup=kb)


async def cmd_delay(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    usage = (
        "Формат: /delay <id контакта> <время | default>\n"
        "Например: /delay 3 30s, /delay 3 10m, /delay 3 2.5h. Варианты: 5s, 30s, 1m, 10m, 1h, 2.5h.\n"
        "ID смотри в /contacts."
    )
    if len(args) < 2 or not args[0].isdigit():
        await update.message.reply_text(usage)
        return
    cid = int(args[0])
    contact = cdb.get_contact(cid)
    if not contact:
        await update.message.reply_text("Контакт не найден.")
        return
    raw = " ".join(args[1:]).strip().lower()
    try:
        if raw in {"default", "d", "по_умолчанию"}:
            cdb.update_contact(cid, read_delay_seconds=None)
        else:
            seconds = parse_delay(raw)
            if seconds is None:
                await update.message.reply_text(usage)
                return
            cdb.update_contact(cid, read_delay_seconds=seconds)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return
    await update.message.reply_text(f"Время игнора для «{contact['name']}»: {_delay_label(cdb.get_contact(cid))} ✅")


async def cmd_limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    usage = "Формат: /limit <id контакта> <число в час | default>\nID смотри в /contacts."
    if len(args) != 2 or not args[0].isdigit():
        await update.message.reply_text(usage)
        return
    cid = int(args[0])
    contact = cdb.get_contact(cid)
    if not contact:
        await update.message.reply_text("Контакт не найден.")
        return
    raw = args[1].strip().lower()
    try:
        if raw in {"default", "d", "по_умолчанию"}:
            cdb.update_contact(cid, max_replies_per_hour=None)
        elif raw.isdigit():
            cdb.update_contact(cid, max_replies_per_hour=int(raw))
        else:
            await update.message.reply_text(usage)
            return
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return
    await update.message.reply_text(f"Лимит для «{contact['name']}»: {_limit_label(cdb.get_contact(cid))} ✅")


async def cmd_remember(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parsed = _parse_id_and_text(context.args or [])
    if not parsed:
        await update.message.reply_text("Формат: /remember <id контакта> <факт>")
        return
    cid, text = parsed
    if not cdb.get_contact(cid):
        await update.message.reply_text("Контакт не найден.")
        return
    try:
        cdb.add_fact(cid, "от владельца", text, "owner")
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return
    await update.message.reply_text("Запомнила ✅")


# ---------------------------------------------------------------- ожидание ввода (паттерн / факт / свой ответ)


async def handle_awaited_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Если ждём от владельца текст для паттерна/факта/ответа — обрабатывает его. True, если обработано."""
    pending = context.user_data.get("await")
    if not pending:
        return False
    text = (update.message.text or "").strip()
    kind, ref = pending["kind"], pending["id"]
    context.user_data.pop("await", None)
    try:
        if kind == "pattern":
            cdb.add_pattern(ref, text)
            where = "/style" if ref == cdb.GLOBAL else "«🧩 Паттерны» в карточке контакта"
            await update.message.reply_text(f"Паттерн добавлен ✅ Ещё один? Жми «➕ Добавить паттерн» в {where}.")
        elif kind == "fact":
            cdb.add_fact(ref, "от владельца", text, "owner")
            await update.message.reply_text("Запомнила ✅")
        elif kind == "edit_fact":
            page = int(pending.get("page", 0))
            back = InlineKeyboardMarkup([[InlineKeyboardButton("🧠 К списку памяти", callback_data=f"am:p:{page}")]])
            if cdb.update_fact_text(ref, text):
                await update.message.reply_text("Готово ✅ Текст факта обновлён.", reply_markup=back)
            else:
                await update.message.reply_text("Этого факта уже нет — возможно, его удалили.", reply_markup=back)
        elif kind == "rate_limit":
            if not text.isdigit():
                raise ValueError("Нужно целое число, например 15.")
            cdb.update_contact(ref, max_replies_per_hour=int(text))
            await update.message.reply_text(f"Лимит: {int(text)} в час ✅")
        elif kind == "edit_review":
            await send_review_text(update.message, context, ref, text)
    except ValueError as exc:
        await update.message.reply_text(f"Не получилось: {exc}")
    return True


async def send_review_text(message, context: ContextTypes.DEFAULT_TYPE, review_id: int, text: str):
    review = cdb.get_review(review_id)
    if not review:
        await message.reply_text("Эта передача не найдена.")
        return
    contact = cdb.get_contact(review["contact_id"])
    if not contact or not contact.get("bc_id"):
        await message.reply_text("Не могу отправить: чат не привязан или нет бизнес-подключения.")
        return
    if not cdb.resolve_review(review_id, "sent"):
        await message.reply_text("Эта передача уже обработана.")
        return
    try:
        await engine_of(context).send_as_owner(contact, text, source="owner_approved")
    except Exception as exc:  # noqa: BLE001
        cdb.reopen_review(review_id)
        await message.reply_text(f"Не удалось отправить: {exc}")
        return
    await message.reply_text(f"✉️ Отправлено в чат с {contact['name']}.")


# ---------------------------------------------------------------- импорт переписки


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    doc = message.document
    if doc.file_size and doc.file_size > MAX_BOT_FILE:
        await message.reply_text(
            "Файл больше 20 МБ — Telegram не даёт боту его скачать. Импортируй через терминал:\n"
            "python manage_contacts.py import путь/к/файлу.zip --name \"Имя\""
        )
        return
    name_hint, owner_hint = None, None
    caption = (message.caption or "").strip()
    if caption:
        bits = [b.strip() for b in caption.split("|")]
        name_hint = bits[0] or None
        owner_hint = bits[1] if len(bits) > 1 and bits[1] else None

    status = await message.reply_text("⏳ Скачиваю файл…")
    log.info("Импорт: получен файл %s (%s байт)", doc.file_name, doc.file_size)
    try:
        tg_file = await asyncio.wait_for(doc.get_file(), timeout=45)
        data = bytes(await asyncio.wait_for(tg_file.download_as_bytearray(), timeout=90))
        log.info("Импорт: скачано %s байт, разбираю", len(data))
        await status.edit_text("⏳ Читаю экспорт…")
        parsed = await asyncio.wait_for(
            asyncio.to_thread(parse_export, doc.file_name or "export.html", data, owner_hint),
            timeout=120,
        )
        log.info("Импорт: разобрано %s сообщений", len(parsed.messages))
    except asyncio.TimeoutError:
        log.error("Импорт: таймаут")
        await status.edit_text(
            "❌ Не дождалась ответа от Telegram или разбор завис. Пришли файл ещё раз; "
            "если повторится — импортируй через терминал: python manage_contacts.py import файл --name \"Имя\""
        )
        return
    except ImportError_ as exc:
        await status.edit_text(f"❌ {exc}")
        return
    except Exception:  # noqa: BLE001
        log.exception("Ошибка чтения экспорта")
        await status.edit_text("❌ Не удалось прочитать файл. Пришли HTML или ZIP из Telegram Desktop.")
        return

    if parsed.needs_owner_choice:
        token = secrets.token_hex(4)
        context.application.bot_data.setdefault("imports", {})[token] = (parsed, name_hint)
        rows = [
            [InlineKeyboardButton(f"Я — {s}", callback_data=f"io:{token}:{i}")]
            for i, s in enumerate(parsed.senders)
        ]
        await status.edit_text(
            f"Нашла {len(parsed.messages)} сообщений. Не поняла, кто из участников — ты. Выбери:",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return
    await finish_import(status, context, parsed, name_hint)


async def finish_import(status_message, context: ContextTypes.DEFAULT_TYPE, parsed: ParsedChat, name_hint: str | None):
    contact_name = (name_hint or parsed.contact_name or parsed.title or "Контакт").strip()
    existing = cdb.find_contacts_by_name(contact_name)
    if existing:
        contact_id = existing[0]["id"]
        cdb.update_contact(contact_id, owner_label=parsed.owner_name)
    else:
        contact_id = cdb.create_contact(contact_name, mode="pause")
        cdb.update_contact(contact_id, owner_label=parsed.owner_name)

    items = to_db_items(parsed)
    added = await asyncio.to_thread(cdb.add_messages_bulk, contact_id, items, "import")
    await status_message.edit_text(
        f"✅ Импортировала {added} новых сообщений ({len(items)} в файле). Анализирую динамику и твою манеру…"
    )

    try:
        result = await asyncio.to_thread(profile_ai.rebuild_for_contact, contact_id)
        tail = f"Профиль построен, фактов в памяти: {result['facts_added']}."
    except ValueError as exc:
        tail = f"Профиль не построен: {exc}"
    except Exception:  # noqa: BLE001
        log.exception("Ошибка построения профиля")
        tail = "Профиль не удалось построить (ошибка модели). Повтори кнопкой «Перестроить профиль»."

    trimmed = await engine_of(context).trim_history(contact_id)
    if trimmed:
        tail += f"\nОставила последние {config.MAX_STORED_MESSAGES} сообщений, старые удалила (профиль и факты сохранены)."

    contact = cdb.get_contact(contact_id)
    first, last = parsed.messages[0]["sent_at"], parsed.messages[-1]["sent_at"]
    summary = (
        f"📥 Контакт «{contact['name']}»\n"
        f"Период: {first:%d.%m.%Y} — {last:%d.%m.%Y}\n"
        f"Собеседник: {parsed.contact_name} · ты: {parsed.owner_name}\n"
        f"{tail}\n\n"
        f"Режим сейчас: {cdb.MODE_LABELS[contact['mode']]}. "
        f"Если роли определились наоборот — нажми «Поменять роли»."
    )
    kb = contact_card_keyboard(contact).inline_keyboard
    kb = [list(row) for row in kb]
    kb.insert(0, [InlineKeyboardButton("🔁 Поменять роли", callback_data=f"im:{contact_id}")])
    await status_message.edit_text(summary, reply_markup=InlineKeyboardMarkup(kb))


# ---------------------------------------------------------------- callbacks


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin_user(update):
        await query.answer("Нет доступа", show_alert=True)
        return
    try:
        await query.answer()
    except Exception as exc:  # noqa: BLE001 — «Query is too old»: кнопку нажали давно, действие всё равно выполняем
        log.info("callback answer не удался: %s", exc)
    parts = query.data.split(":")
    action = parts[0]
    try:
        handler = CALLBACKS[action]
    except KeyError:
        return
    try:
        coro = handler(query, context, parts[1:])
        if action == "rv":  # отправку ответа не прерываем: иначе непонятно, ушло ли сообщение
            await coro
        else:
            await stoppable.run(context, CALLBACK_NAMES.get(action, "действие с кнопки"), coro)
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, BadRequest) and "message is not modified" in str(exc).lower():
            return  # повторное нажатие: на экране уже то же самое
        log.exception("Ошибка callback %s", query.data)
        await query.message.reply_text("Не получилось выполнить действие. Подробности в логах.")


async def _show_card(query, contact_id: int):
    def view():
        contact = cdb.get_contact(contact_id)
        return (contact_card_text(contact), contact_card_keyboard(contact)) if contact else None

    result = await asyncio.to_thread(view)
    if not result:
        await query.message.reply_text("Контакт не найден.")
        return
    await query.edit_message_text(result[0], reply_markup=result[1])


async def cb_contact(query, context, args):
    await _show_card(query, int(args[0]))


async def cb_list(query, context, args):
    text, kb = await asyncio.to_thread(contacts_list_view)
    await query.edit_message_text(text, reply_markup=kb)


async def cb_mode(query, context, args):
    contact_id, mode = int(args[0]), args[1]
    contact = cdb.get_contact(contact_id)
    if not contact or mode not in cdb.MODES:
        return
    if mode != "pause" and not contact.get("tg_chat_id"):
        await query.message.reply_text(
            "Чат ещё не привязан: бот привяжет его, когда человек напишет через Business. "
            "Режим сохранён, но отвечать начнёт после привязки."
        )
    cdb.set_mode(contact_id, mode)
    if mode == "pause":
        state = engine_of(context).state(contact_id)
        if state.task and not state.task.done() and state.phase != "sending":
            state.task.cancel()
    await _show_card(query, contact_id)


async def cb_profile(query, context, args):
    contact = await asyncio.to_thread(cdb.get_contact, int(args[0]))
    if not contact:
        return
    text = profile_ai.render_profile(cdb.get_profile(contact), cdb.get_stats(contact))
    await send_long(query.message, f"📋 Профиль: {contact['name']}\n\n{text}")


async def cb_rebuild(query, context, args):
    contact_id = int(args[0])
    note = await query.message.reply_text("⏳ Перестраиваю профиль…")
    try:
        result = await asyncio.to_thread(profile_ai.rebuild_for_contact, contact_id)
        await note.edit_text(f"✅ Профиль обновлён. Фактов из переписки: {result['facts_added']}.")
    except ValueError as exc:
        await note.edit_text(f"❌ {exc}")
    except Exception:  # noqa: BLE001
        log.exception("Ошибка перестройки профиля")
        await note.edit_text("❌ Ошибка модели. Попробуй позже.")


def _patterns_view(contact_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Список паттернов контакта; contact_id == 0 — общие паттерны для всех чатов."""
    is_global = contact_id == cdb.GLOBAL
    contact = None if is_global else cdb.get_contact(contact_id)
    if not is_global and not contact:
        return "Контакт не найден.", InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Контакты", callback_data="cl:0")]])
    patterns = cdb.get_patterns(contact_id)
    title = "🌐 Общие паттерны (для всех чатов)" if is_global else f"🧩 Паттерны: {contact['name']}"
    lines = [title, ""]
    rows = []
    for p in patterns:
        mark = "✅" if p["enabled"] else "⏸"
        lines.append(f"{mark} #{p['id']}: {p['text']}")
        rows.append(
            [
                InlineKeyboardButton(f"{'Выкл' if p['enabled'] else 'Вкл'} #{p['id']}", callback_data=f"pg:{contact_id}:{p['id']}"),
                InlineKeyboardButton(f"🗑 #{p['id']}", callback_data=f"pd:{contact_id}:{p['id']}"),
            ]
        )
    if not patterns:
        if is_global:
            lines.append("Пока нет.\n" + GLOBAL_HINT)
        else:
            lines.append("Пока нет. Паттерн — правило для этого человека, например:\n"
                         "• не используй эмодзи\n• отвечай коротко, без вопросов в конце\n"
                         "• спрашивает про учёбу => отвечай одной фразой и меняй тему")
    elif is_global:
        lines.append("\nПаттерн для конкретного человека важнее общего. Угрозы и унижение бот не пишет никогда.")
    rows.append([InlineKeyboardButton("➕ Добавить паттерн", callback_data=f"pa:{contact_id}")])
    rows.append(
        [InlineKeyboardButton("⬅️ Контакты", callback_data="cl:0")]
        if is_global
        else [InlineKeyboardButton("⬅️ Карточка", callback_data=f"ct:{contact_id}")]
    )
    return "\n".join(lines)[:3900], InlineKeyboardMarkup(rows)


async def cb_patterns(query, context, args):
    contact_id = int(args[0])
    text, kb = await asyncio.to_thread(_patterns_view, contact_id)
    await query.edit_message_text(text, reply_markup=kb)


async def cb_pattern_add(query, context, args):
    contact_id = int(args[0])
    context.user_data["await"] = {"kind": "pattern", "id": contact_id}
    if contact_id == cdb.GLOBAL:
        await query.message.reply_text(
            "Пришли общий паттерн одним сообщением (до 3000 символов): описание характера, когда можно "
            "грубить и когда нет, какие словечки использовать. Можно несколькими сообщениями по очереди — "
            "каждый раз жми «➕ Добавить паттерн». /cancel — отмена."
        )
        return
    await query.message.reply_text(
        "Пришли текст паттерна одним сообщением.\n"
        "Просто правило («не используй эмодзи») или «триггер => ответ». /cancel — отмена."
    )


async def cb_pattern_delete(query, context, args):
    cdb.delete_pattern(int(args[0]), int(args[1]))
    await cb_patterns(query, context, [args[0]])


async def cb_pattern_toggle(query, context, args):
    cdb.toggle_pattern(int(args[0]), int(args[1]))
    await cb_patterns(query, context, [args[0]])


async def cb_rate_limit(query, context, args):
    contact_id = int(args[0])
    contact = cdb.get_contact(contact_id)
    if not contact:
        return
    if len(args) > 1:
        choice = args[1]
        if choice == "c":
            context.user_data["await"] = {"kind": "rate_limit", "id": contact_id}
            await query.message.reply_text("Пришли число автоответов в час для этого чата (1–500). /cancel — отмена.")
            return
        try:
            cdb.update_contact(contact_id, max_replies_per_hour=None if choice == "d" else int(choice))
        except ValueError as exc:
            await query.message.reply_text(str(exc))
            return
        contact = cdb.get_contact(contact_id)
    row = [InlineKeyboardButton(str(n), callback_data=f"rl:{contact_id}:{n}") for n in LIMIT_PRESETS]
    kb = InlineKeyboardMarkup(
        [
            row,
            [
                InlineKeyboardButton("✍️ Своё число", callback_data=f"rl:{contact_id}:c"),
                InlineKeyboardButton("↩️ По умолчанию", callback_data=f"rl:{contact_id}:d"),
            ],
            [InlineKeyboardButton("⬅️ Карточка", callback_data=f"ct:{contact_id}")],
        ]
    )
    await query.edit_message_text(
        f"⏱ Лимит автоответов для «{contact['name']}»\n"
        f"Сейчас: {_limit_label(contact)}\n\n"
        "Считаются отправленные сообщения за последний час. При превышении контакт ставится на паузу, "
        "а тебе приходит уведомление.",
        reply_markup=kb,
    )


async def cb_read_delay(query, context, args):
    contact_id = int(args[0])
    contact = cdb.get_contact(contact_id)
    if not contact:
        return
    if len(args) > 1:
        try:
            cdb.update_contact(
                contact_id, read_delay_seconds=None if args[1] == "d" else int(args[1])
            )
        except ValueError as exc:
            await query.message.reply_text(str(exc))
            return
        contact = cdb.get_contact(contact_id)
    current = contact.get("read_delay_seconds")
    buttons = [
        InlineKeyboardButton(
            ("✅ " if current == n else "") + cdb.format_delay(n), callback_data=f"rd:{contact_id}:{n}"
        )
        for n in cdb.READ_DELAY_PRESETS
    ]
    kb = InlineKeyboardMarkup(
        [
            *[buttons[i:i + 3] for i in range(0, len(buttons), 3)],
            [InlineKeyboardButton(("✅ " if not current else "") + "↩️ По умолчанию", callback_data=f"rd:{contact_id}:d")],
            [InlineKeyboardButton("⬅️ Карточка", callback_data=f"ct:{contact_id}")],
        ]
    )
    await query.edit_message_text(
        f"🙈 Время игнора для «{contact['name']}»\n"
        f"Сейчас: {_delay_label(contact)}\n\n"
        "Бот прочитает сообщения этого контакта не раньше, чем через выбранное время после того, как пришло "
        "первое из них, и только потом начнёт отвечать. Новые сообщения отсчёт не сбрасывают. "
        "Деньги, интим, здоровье и «ты бот?» бот передаёт тебе сразу, без ожидания. "
        "Кнопка «Общаться вместо меня сейчас» один раз пропускает ожидание.",
        reply_markup=kb,
    )


async def cb_memory(query, context, args):
    contact_id = int(args[0])
    contact = await asyncio.to_thread(cdb.get_contact, contact_id)
    if not contact:
        return
    facts = await asyncio.to_thread(cdb.get_facts_for, contact_id)
    lines = [f"🧠 Память: {contact['name']}", ""]
    rows = []
    for f in facts[:30]:
        tag = {"import": "📥", "auto": "🤖", "owner": "✍️"}.get(f["source"], "•")
        lines.append(f"{tag} #{f['id']} [{f['category']}] {f['fact']}")
        rows.append([InlineKeyboardButton(f"🗑 #{f['id']}", callback_data=f"fd:{contact_id}:{f['id']}")])
    if not facts:
        lines.append("Пока пусто.")
    lines.append("\n📥 из импорта · 🤖 из живой переписки · ✍️ от тебя")
    rows.append([InlineKeyboardButton("➕ Добавить факт", callback_data=f"mf:{contact_id}")])
    rows.append([InlineKeyboardButton("⬅️ Карточка", callback_data=f"ct:{contact_id}")])
    await query.edit_message_text("\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup(rows))


async def cb_fact_add(query, context, args):
    context.user_data["await"] = {"kind": "fact", "id": int(args[0])}
    await query.message.reply_text("Пришли факт об этом человеке одним сообщением. /cancel — отмена.")


async def cb_fact_delete(query, context, args):
    cdb.delete_fact_for(int(args[0]), int(args[1]))
    await cb_memory(query, context, [args[0]])


async def cb_review(query, context, args):
    action, review_id = args[0], int(args[1])
    review = cdb.get_review(review_id)
    if not review:
        await query.message.reply_text("Эта передача не найдена.")
        return
    if review["status"] != "pending":
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("Эта передача уже обработана.")
        return
    if action == "x":
        cdb.resolve_review(review_id, "dismissed")
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("Пропустила. Ничего не отправлено.")
    elif action == "s":
        if not review.get("draft"):
            await query.message.reply_text("Черновика нет — нажми «Написать ответ».")
            return
        await query.edit_message_reply_markup(reply_markup=None)
        await send_review_text(query.message, context, review_id, review["draft"])
    elif action == "e":
        context.user_data["await"] = {"kind": "edit_review", "id": review_id}
        await query.message.reply_text(
            "Пришли текст ответа одним сообщением — отправлю его в чат от твоего имени. /cancel — отмена."
        )


async def cb_link(query, context, args):
    contact_id, chat_id = int(args[0]), int(args[1])
    contact = cdb.get_contact(contact_id)
    if not contact:
        return
    chat = _FakeChat(chat_id)
    pending = context.application.bot_data.get("pending_first", {}).get(str(chat_id), [])
    bc_id = pending[-1][3] if pending else None
    link_new_chat(contact_id, chat, bc_id, context)
    cdb.unignore_chat(chat_id)
    await query.edit_message_text(
        f"🔗 Чат привязан к «{contact['name']}». Режим: {cdb.MODE_LABELS[contact['mode']]}.",
        reply_markup=contact_card_keyboard(cdb.get_contact(contact_id)),
    )


async def cb_new_contact(query, context, args):
    chat_id = int(args[0])
    pending = context.application.bot_data.get("pending_first", {}).get(str(chat_id), [])
    bc_id = pending[-1][3] if pending else None
    try:
        chat = await context.bot.get_chat(chat_id)
        name = " ".join(p for p in (chat.first_name, chat.last_name) if p) or chat.title or str(chat_id)
        username = chat.username
    except Exception:  # noqa: BLE001
        name, username = f"Чат {chat_id}", None
    contact_id = cdb.create_contact(name, chat_id, username, mode="pause")
    if bc_id:
        cdb.update_contact(contact_id, bc_id=bc_id)
    flush_pending_first(contact_id, chat_id, context)
    contact = cdb.get_contact(contact_id)
    await query.edit_message_text(
        "➕ Создала контакт без истории. Он на паузе. Чтобы бот писал в твоей манере, "
        "пришли экспорт переписки с этим человеком (подпись: «" + name + "»).",
        reply_markup=contact_card_keyboard(contact),
    )


async def cb_ignore(query, context, args):
    cdb.ignore_chat(args[0])
    context.application.bot_data.get("pending_first", {}).pop(str(args[0]), None)
    await query.edit_message_text("🚫 Чат игнорируется: бот в нём не отвечает и больше не спрашивает.")


async def cb_import_swap(query, context, args):
    contact_id = int(args[0])
    changed = cdb.swap_import_roles(contact_id)
    note = await query.message.reply_text(f"🔁 Поменяла роли у {changed} сообщений. Перестраиваю профиль…")
    try:
        await asyncio.to_thread(profile_ai.rebuild_for_contact, contact_id)
        await note.edit_text("✅ Готово, профиль перестроен.")
    except Exception as exc:  # noqa: BLE001
        await note.edit_text(f"Роли поменяла, но профиль не перестроился: {exc}")


async def cb_import_owner(query, context, args):
    token, index = args[0], int(args[1])
    entry = context.application.bot_data.get("imports", {}).pop(token, None)
    if not entry:
        await query.edit_message_text("Эта загрузка устарела. Пришли файл заново.")
        return
    parsed, name_hint = entry
    set_owner(parsed, parsed.senders[index])
    await query.edit_message_text("⏳ Импортирую…")
    await finish_import(query.message, context, parsed, name_hint)


async def cb_global_pause(query, context, args):
    paused = args[0] == "1"
    cdb.set_global_pause(paused)
    if paused:
        engine_of(context).cancel_all()
    await cb_list(query, context, [])


async def cb_delete_ask(query, context, args):
    contact_id = int(args[0])
    contact = cdb.get_contact(contact_id)
    if not contact:
        return
    await query.edit_message_text(
        f"Удалить «{contact['name']}» вместе с историей, профилем, памятью и паттернами? Это необратимо.",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🗑 Да, удалить", callback_data=f"dc2:{contact_id}")],
                [InlineKeyboardButton("Отмена", callback_data=f"ct:{contact_id}")],
            ]
        ),
    )


async def cb_delete_confirm(query, context, args):
    contact_id = int(args[0])
    state = engine_of(context).state(contact_id)
    if state.task and not state.task.done():
        state.task.cancel()
    cdb.delete_contact(contact_id)
    await cb_list(query, context, [])


# ---------------------------------------------------------------- ручная привязка и «общаться сейчас»

CANCEL_LINK = "Отмена привязки"


async def cb_link_pick(query, context, args):
    contact = cdb.get_contact(int(args[0]))
    if not contact:
        return
    context.user_data.pop("await", None)
    context.user_data["link_contact"] = contact["id"]
    keyboard = ReplyKeyboardMarkup(
        [
            [KeyboardButton(
                "👤 Выбрать человека",
                request_users=KeyboardButtonRequestUsers(
                    request_id=1, user_is_bot=False, request_name=True, request_username=True
                ),
            )],
            [KeyboardButton(CANCEL_LINK)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await query.message.reply_text(
        f"С кем связать контакт «{contact['name']}»? Нажми кнопку внизу и выбери человека.",
        reply_markup=keyboard,
    )


async def on_users_shared(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    contact_id = context.user_data.pop("link_contact", None)
    contact = cdb.get_contact(contact_id) if contact_id else None
    if not contact:
        await message.reply_text(
            "Открой карточку контакта и нажми «Привязать чат» ещё раз.", reply_markup=main_menu_keyboard()
        )
        return
    user = message.users_shared.users[0]
    chat_id = user.user_id
    previous = cdb.get_contact_by_chat(chat_id)
    pending = context.application.bot_data.get("pending_first", {}).get(str(chat_id), [])
    bc_id = (pending[-1][3] if pending else None) or current_bc_id() or contact.get("bc_id")
    if previous and previous["id"] != contact["id"]:
        state = engine_of(context).state(previous["id"])
        if state.task and not state.task.done() and state.phase != "sending":
            state.task.cancel()
    cdb.link_chat(contact["id"], chat_id, user.username, bc_id)
    cdb.unignore_chat(chat_id)
    flush_pending_first(contact["id"], chat_id, context)
    note = f"🔗 Чат привязан к «{contact['name']}»."
    if previous and previous["id"] != contact["id"]:
        note += (
            f"\nОн был привязан к «{previous['name']}» — оттуда отвязала. "
            "Паттерны и память того контакта остались в нём: перенеси нужные."
        )
    if not bc_id:
        note += "\nБизнес-подключение пока не вижу: отвечать смогу после первого сообщения от этого человека."
    await message.reply_text(note, reply_markup=main_menu_keyboard())
    fresh = cdb.get_contact(contact["id"])
    await message.reply_text(contact_card_text(fresh), reply_markup=contact_card_keyboard(fresh))


async def cb_start_now(query, context, args):
    contact_id = int(args[0])
    contact = cdb.get_contact(contact_id)
    if not contact:
        return
    if not contact.get("tg_chat_id"):
        await query.message.reply_text("Сначала нажми «Привязать чат».")
        return
    if not contact.get("bc_id"):
        bc_id = current_bc_id()
        if not bc_id:
            await query.message.reply_text(
                "Нет бизнес-подключения. Проверь Telegram Business → Чат-боты и дождись сообщения от человека."
            )
            return
        cdb.update_contact(contact_id, bc_id=bc_id)
    if cdb.is_globally_paused():
        await query.message.reply_text("Включена общая пауза. Сними её: /resume_all")
        return
    if cdb.is_sleeping():
        await query.message.reply_text("Сейчас отбой. Сначала нажми «☀️ Подъём» (/wake).")
        return
    notes = []
    if contact["mode"] == "pause":
        cdb.set_mode(contact_id, "careful")
        notes.append("Контакт был на паузе — включила осторожный режим.")
    if engine_of(context).start_now(contact_id):
        notes.append("Отвечаю на неотвеченные сообщения (обычно в пределах пары минут).")
    else:
        notes.append("Неотвеченных сообщений нет — отвечу на следующее без ожидания.")
    await query.message.reply_text(f"💬 {contact['name']}: " + " ".join(notes))
    await _show_card(query, contact_id)


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    label = stoppable.stop_last(context)
    waiting = context.user_data.pop("await", None)
    linking = context.user_data.pop("link_contact", None)
    if label:
        text = f"⏹ Остановила: {label}. Автоответы контактам продолжают работать."
    elif waiting or linking:
        text = "⏹ Отменила ожидание ввода."
    else:
        text = "Сейчас нет команд, которые можно остановить."
    await update.message.reply_text(text, reply_markup=main_menu_keyboard() if linking else None)


# ---------------------------------------------------------------- память обо всех

MEM_PAGE_SIZE = 6
_SOURCE_TAGS = {"import": "📥", "auto": "🤖", "owner": "✍️"}


def _short(text: str, limit: int = 260) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def all_memory_view(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    """Все факты всех контактов единым списком (сначала новые), у каждого подпись — чей это факт."""
    facts = cdb.get_all_facts()
    total = len(facts)
    pages = max(1, -(-total // MEM_PAGE_SIZE))
    page = min(max(0, int(page)), pages - 1)
    chunk = facts[page * MEM_PAGE_SIZE : (page + 1) * MEM_PAGE_SIZE]
    lines = [
        f"🧠 Память обо всех · {total} шт. · стр. {page + 1}/{pages}",
        f"✏️ — изменить текст, 🗑 — удалить. На каждого человека хранится до {cdb.MAX_FACTS} моментов, старые удаляются.",
        "",
    ]
    rows = []
    if not chunk:
        lines.append("Пока пусто.")
    for number, f in enumerate(chunk, 1):
        name = f.get("contact_name") or "без контакта"
        tag = _SOURCE_TAGS.get(f["source"], "•")
        lines.append(f"{number}. 👤 {name} {tag}\n[{f['category']}] {_short(f['fact'])}")
        rows.append(
            [
                InlineKeyboardButton(f"✏️ {number}", callback_data=f"am:e:{f['id']}:{page}"),
                InlineKeyboardButton(f"🗑 {number}", callback_data=f"am:d:{f['id']}:{page}"),
            ]
        )
    lines.append("\n📥 из импорта · 🤖 из живой переписки · ✍️ от тебя")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"am:p:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"am:p:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("⬅️ Контакты", callback_data="cl:0")])
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)


async def cmd_allmemory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = await asyncio.to_thread(all_memory_view, 0)
    await update.message.reply_text(text, reply_markup=kb)


async def cb_all_memory(query, context, args):
    action = args[0] if args else "p"
    page = int(args[-1]) if len(args) > 1 and args[-1].lstrip("-").isdigit() else 0
    if action == "e":  # изменить текст
        fact = await asyncio.to_thread(cdb.get_fact, int(args[1]))
        if not fact:
            await query.message.reply_text("Этого факта уже нет.")
        else:
            context.user_data["await"] = {"kind": "edit_fact", "id": fact["id"], "page": page}
            await query.message.reply_text(
                f"✏️ Факт про «{fact.get('contact_name') or 'без контакта'}» сейчас:\n\n{fact['fact']}\n\n"
                "Пришли новый текст одним сообщением (можно скопировать этот и поправить). /cancel — отмена."
            )
            return
    elif action == "d":  # спросить подтверждение
        fact = await asyncio.to_thread(cdb.get_fact, int(args[1]))
        if fact:
            kb = InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton("🗑 Да, удалить", callback_data=f"am:y:{fact['id']}:{page}"),
                    InlineKeyboardButton("Отмена", callback_data=f"am:p:{page}"),
                ]]
            )
            await query.edit_message_text(
                f"Удалить факт про «{fact.get('contact_name') or 'без контакта'}»?\n\n{_short(fact['fact'], 600)}",
                reply_markup=kb,
            )
            return
    elif action == "y":  # удалить
        await asyncio.to_thread(cdb.delete_fact_by_id, int(args[1]))
    text, kb = await asyncio.to_thread(all_memory_view, page)
    await query.edit_message_text(text, reply_markup=kb)


# ---------------------------------------------------------------- симулятор


def _sim_picker() -> tuple:
    contacts = cdb.list_contacts()
    if not contacts:
        return "Пока нет контактов: пришли HTML-экспорт переписки — создам контакт, и можно будет симулировать.", None
    rows = [[InlineKeyboardButton(f"🎭 {c['name']}", callback_data=f"sm:s:{c['id']}")] for c in contacts]
    rows.append([InlineKeyboardButton("⬅️ Контакты", callback_data="cl:0")])
    return "С кем симулировать переписку? Я буду отвечать так, как отвечаю этому человеку.", InlineKeyboardMarkup(rows)


async def cmd_sim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = await asyncio.to_thread(_sim_picker)
    await update.message.reply_text(text, reply_markup=kb)


async def cmd_stopsim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if simulator.end(context):
        await update.message.reply_text("🎭 Симулятор выключен. Дальше я снова работаю как обычно.", reply_markup=main_menu_keyboard())
    else:
        await update.message.reply_text("Симулятор и так не включён. Запустить: /sim", reply_markup=main_menu_keyboard())


async def cb_sim(query, context, args):
    action = args[0] if args else "l"
    if action == "l":
        text, kb = await asyncio.to_thread(_sim_picker)
        await query.message.reply_text(text, reply_markup=kb)
    elif action == "s":
        contact = await asyncio.to_thread(cdb.get_contact, int(args[1]))
        if not contact:
            await query.message.reply_text("Контакт не найден.")
            return
        simulator.begin(context, contact)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Закончить симулятор", callback_data="sm:x")]])
        await query.message.reply_text(simulator.intro_text(contact), reply_markup=kb)
    elif action == "x":
        done = simulator.end(context)
        await query.message.reply_text(
            "🎭 Симулятор выключен." if done else "Симулятор и так не включён.", reply_markup=main_menu_keyboard()
        )


CALLBACK_NAMES = {
    "ct": "карточка контакта",
    "cl": "список контактов",
    "pf": "просмотр профиля",
    "mm": "просмотр памяти",
    "am": "память обо всех",
    "pt": "просмотр паттернов",
    "rb": "перестройка профиля",
    "im": "смена ролей и перестройка профиля",
    "io": "импорт переписки",
}


class _FakeChat:
    """Минимум полей чата для привязки по callback (имя/ник нам уже не важны)."""

    def __init__(self, chat_id: int):
        self.id = chat_id
        self.username = None


CALLBACKS = {
    "ct": cb_contact,
    "cl": cb_list,
    "md": cb_mode,
    "pf": cb_profile,
    "rb": cb_rebuild,
    "pt": cb_patterns,
    "pa": cb_pattern_add,
    "pd": cb_pattern_delete,
    "pg": cb_pattern_toggle,
    "mm": cb_memory,
    "mf": cb_fact_add,
    "fd": cb_fact_delete,
    "rv": cb_review,
    "ln": cb_link,
    "nc": cb_new_contact,
    "ig": cb_ignore,
    "im": cb_import_swap,
    "io": cb_import_owner,
    "gp": cb_global_pause,
    "dc": cb_delete_ask,
    "dc2": cb_delete_confirm,
    "lk": cb_link_pick,
    "go": cb_start_now,
    "rl": cb_rate_limit,
    "rd": cb_read_delay,
    "nt": cb_night,
    "am": cb_all_memory,
    "sm": cb_sim,
}
