import asyncio

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    TypeHandler,
    filters,
)

from config import TELEGRAM_BOT_TOKEN, ADMIN_TELEGRAM_ID
from memory.database import init_db, resolve_draft
from ai.agent import process_message
from ai.engine import AutoReplyEngine
from telegram_integration import admin, simulator, stoppable
from telegram_integration.business import TelegramTransport, on_any_update


def is_admin(update: Update) -> bool:
    return (
        bool(ADMIN_TELEGRAM_ID)
        and update.effective_user is not None
        and str(update.effective_user.id) == ADMIN_TELEGRAM_ID
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:  # бизнес-апдейты сюда попадать не должны
        return
    if not is_admin(update):
        await update.message.reply_text(
            "Этот помощник доступен только владельцу."
        )
        return

    await update.message.reply_text(admin.HELP_TEXT, reply_markup=admin.main_menu_keyboard())


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Личка владельца с ботом: ввод паттерна/факта/ответа, иначе — черновик (как раньше)."""
    if update.message is None:
        return
    if not is_admin(update):
        await update.message.reply_text(
            "Этот помощник доступен только владельцу."
        )
        return

    if update.message.text == admin.CANCEL_LINK:
        context.user_data.pop("link_contact", None)
        await update.message.reply_text("Ок, не привязываю.", reply_markup=admin.main_menu_keyboard())
        return

    if await admin.handle_menu_button(update, context):
        return

    if await admin.handle_awaited_text(update, context):
        return

    if await simulator.handle_text(update, context):  # режим симулятора: отвечаем сразу, без пауз
        return

    incoming = update.message.text or ""
    chat_id = str(update.effective_chat.id)

    try:
        result = await stoppable.run(
            context, "подготовка черновика", asyncio.to_thread(process_message, chat_id, incoming)
        )
        if result is None:  # остановлено через /stop
            return

        if result["status"] == "memory_saved":
            await update.message.reply_text(
                f"Запомнила и сохранила в память:\n{result['fact']}"
            )
            return

        if result["status"] == "needs_review":
            await update.message.reply_text(
                f"Нужно твоё решение ({result['category']}): "
                f"{result['reason']}"
            )
            return

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "Подтвердить в истории",
                callback_data=f"approve:{result['draft_id']}",
            ),
            InlineKeyboardButton(
                "Отклонить",
                callback_data=f"reject:{result['draft_id']}",
            ),
        ]])

        await update.message.reply_text(
            f"Черновик №{result['draft_id']}:\n\n"
            f"{result['draft']}\n\n"
            "Проверь текст. Он не будет отправлен автоматически.",
            reply_markup=keyboard,
        )

    except Exception:
        await update.message.reply_text(
            "Не удалось подготовить черновик. Проверь настройки модели и логи."
        )


async def handle_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not is_admin(update):
        await query.answer("Нет доступа", show_alert=True)
        return

    await query.answer()

    try:
        action, raw_id = query.data.split(":", 1)
        status = "approved" if action == "approve" else "rejected"
        result = resolve_draft(int(raw_id), status)

        if result["result"] == "resolved":
            message = (
                "Подтверждено и сохранено в историю. "
                "Сообщение не отправлялось."
                if status == "approved"
                else "Черновик отклонён."
            )
        elif result["result"] == "already_resolved":
            message = "Этот черновик уже обработан."
        else:
            message = "Черновик не найден."

        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(message)

    except Exception:
        await query.message.reply_text(
            "Не удалось обработать решение."
        )


def create_application() -> Application:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Добавь TELEGRAM_BOT_TOKEN в окружение")

    if not ADMIN_TELEGRAM_ID:
        raise RuntimeError("Добавь ADMIN_TELEGRAM_ID в окружение")

    if not ADMIN_TELEGRAM_ID.lstrip("-").isdigit():
        raise RuntimeError("ADMIN_TELEGRAM_ID должен быть числом (твой Telegram ID)")

    # concurrent_updates: долгие операции (импорт, профиль) не блокируют остальные апдейты.
    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .connect_timeout(15)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(15)
        .build()
    )

    transport = TelegramTransport(application.bot)
    application.bot_data["transport"] = transport
    application.bot_data["engine"] = AutoReplyEngine(transport)

    # Только личные сообщения владельца боту (не бизнес-сообщения!).
    admin_only = (
        filters.UpdateType.MESSAGE
        & filters.ChatType.PRIVATE
        & filters.User(user_id=int(ADMIN_TELEGRAM_ID))
    )

    application.add_handler(CommandHandler("start", start, filters=filters.UpdateType.MESSAGE))
    application.add_handler(CommandHandler(["help"], admin.cmd_help, filters=admin_only))
    application.add_handler(CommandHandler("contacts", stoppable.wrap("список контактов", admin.cmd_contacts), filters=admin_only))
    application.add_handler(CommandHandler("status", stoppable.wrap("статус", admin.cmd_status), filters=admin_only))
    application.add_handler(CommandHandler("pause_all", admin.cmd_pause_all, filters=admin_only))
    application.add_handler(CommandHandler("resume_all", admin.cmd_resume_all, filters=admin_only))
    application.add_handler(CommandHandler("sleep", admin.cmd_sleep, filters=admin_only))
    application.add_handler(CommandHandler("wake", admin.cmd_wake, filters=admin_only))
    application.add_handler(CommandHandler("stop", admin.cmd_stop, filters=admin_only))
    application.add_handler(MessageHandler(admin_only & filters.StatusUpdate.USERS_SHARED, admin.on_users_shared))
    application.add_handler(CommandHandler("cancel", admin.cmd_cancel, filters=admin_only))
    application.add_handler(CommandHandler("pattern", admin.cmd_pattern, filters=admin_only))
    application.add_handler(CommandHandler("remember", admin.cmd_remember, filters=admin_only))
    application.add_handler(CommandHandler("style", admin.cmd_style, filters=admin_only))
    application.add_handler(CommandHandler("limit", admin.cmd_limit, filters=admin_only))
    application.add_handler(CommandHandler("delay", admin.cmd_delay, filters=admin_only))
    application.add_handler(CommandHandler(["allmemory", "memory_all"], stoppable.wrap("память обо всех", admin.cmd_allmemory), filters=admin_only))
    application.add_handler(CommandHandler("sim", admin.cmd_sim, filters=admin_only))
    application.add_handler(CommandHandler("stopsim", admin.cmd_stopsim, filters=admin_only))

    application.add_handler(
        CallbackQueryHandler(handle_decision, pattern=r"^(approve|reject):\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(admin.on_callback, pattern=admin.CALLBACK_PATTERN)
    )
    application.add_handler(
        MessageHandler(admin_only & filters.Document.ALL, stoppable.wrap("импорт переписки", admin.on_document))
    )
    application.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, handle_text
        )
    )

    # Бизнес-апдейты (подключение и сообщения клиентов) — отдельная группа,
    # чтобы не конфликтовать с обработчиками выше.
    application.add_handler(TypeHandler(Update, on_any_update), group=1)

    return application


def main():
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    init_db()
    # Бизнес-апдейты приходят только если их явно запросить.
    create_application().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
