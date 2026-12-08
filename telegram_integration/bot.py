from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

from config import TELEGRAM_BOT_TOKEN, ADMIN_TELEGRAM_ID
from memory.database import init_db, resolve_draft
from ai.agent import process_message


def is_admin(update: Update) -> bool:
    return bool(ADMIN_TELEGRAM_ID) and update.effective_user is not None and str(update.effective_user.id) == ADMIN_TELEGRAM_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("Этот помощник доступен только владельцу.")
        return
    await update.message.reply_text(
        "Я отдельный AI-помощник. Пришли сообщение — подготовлю черновик. "
        "Подтверждение сохраняет его в историю, но не отправляет собеседнику."
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("Этот помощник доступен только владельцу.")
        return
    incoming = update.message.text or ""
    chat_id = str(update.effective_chat.id)
    try:
        result = process_message(chat_id, incoming)
        if result["status"] == "needs_review":
            await update.message.reply_text(f"Нужно твоё решение ({result['category']}): {result['reason']}")
            return
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("Подтвердить в истории", callback_data=f"approve:{result['draft_id']}"),
            InlineKeyboardButton("Отклонить", callback_data=f"reject:{result['draft_id']}"),
        ]])
        await update.message.reply_text(
            f"Черновик №{result['draft_id']}:\n\n{result['draft']}\n\n"
            "Проверь текст. Он не будет отправлен автоматически.",
            reply_markup=keyboard,
        )
    except Exception:
        await update.message.reply_text("Не удалось подготовить черновик. Проверь настройки модели и логи.")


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
            text = "Подтверждено и сохранено в историю. Сообщение не отправлялось." if status == "approved" else "Черновик отклонён."
        elif result["result"] == "already_resolved":
            text = "Этот черновик уже обработан."
        else:
            text = "Черновик не найден."
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(text)
    except Exception:
        await query.message.reply_text("Не удалось обработать решение.")


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Добавь TELEGRAM_BOT_TOKEN в .env")
    if not ADMIN_TELEGRAM_ID:
        raise RuntimeError("Добавь ADMIN_TELEGRAM_ID в .env")
    init_db()
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(handle_decision, pattern=r"^(approve|reject):\d+$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling()


if __name__ == "__main__":
    main()
