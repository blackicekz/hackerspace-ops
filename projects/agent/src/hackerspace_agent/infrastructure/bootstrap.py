import logging
from typing import Any

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from hackerspace_agent.adapters.telegram_bootstrap import BootstrapCommand, reply_for
from hackerspace_agent.infrastructure.budget_runtime import build_budget
from hackerspace_agent.infrastructure.budget_telegram import TelegramBudget
from hackerspace_agent.infrastructure.config import load_bot_config, load_budget_config
from hackerspace_agent.resources import RESOURCES_SCREEN


def build_application(
    token: str, test_chat_id: int, budget: TelegramBudget | None = None
) -> Application[Any, Any, Any, Any, Any, Any]:
    builder = ApplicationBuilder().token(token)
    if budget is not None:

        async def resume_budget_notifications(
            application: Application[Any, Any, Any, Any, Any, Any],
        ) -> None:
            await budget.deliver_notifications(application.bot)

        builder.post_init(resume_budget_notifications)
    application = builder.build()

    async def handle(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if message is None or message.text is None:
            return
        sender_is_bot = bool(message.from_user and message.from_user.is_bot)
        command = BootstrapCommand(
            chat_id=message.chat_id, text=message.text, sender_is_bot=sender_is_bot
        )
        reply = reply_for(command, test_chat_id)
        if reply is not None:
            await message.reply_text(reply)

    async def show_resources(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if message is None or (message.from_user is not None and message.from_user.is_bot):
            return
        if message.chat.type == "private" or message.chat_id == test_chat_id:
            await message.reply_text(RESOURCES_SCREEN, disable_web_page_preview=True)

    async def show_my_id(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if message is None or message.from_user is None or message.from_user.is_bot:
            return
        if message.chat.type == "private":
            await message.reply_text(f"Ваш Telegram ID: {message.from_user.id}")
        elif message.chat.type in {"group", "supergroup"}:
            await message.reply_text(f"ID этого чата: {message.chat_id}")

    application.add_handler(CommandHandler(["start", "help"], handle))
    application.add_handler(CommandHandler("getmyid", show_my_id))
    application.add_handler(CommandHandler("resources", show_resources))
    if budget is not None:

        async def handle_budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            await budget.handle(update, context.bot)

        async def accept_budget_notice(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
            await budget.accept_notice(update)

        async def select_budget_case(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            args = context.args or []
            await budget.select_case(update, context.bot, " ".join(args) if args else None)

        async def budget_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            await budget.handle_decision_button(update, context.bot)

        application.add_handler(
            CallbackQueryHandler(budget_button, pattern=r"^budget:(yes|no):[a-f0-9]{24}$")
        )
        application.add_handler(CommandHandler("budget_accept", accept_budget_notice))
        application.add_handler(CommandHandler("budget_case", select_budget_case))
        application.add_handler(
            MessageHandler(
                filters.ChatType.PRIVATE
                & ~filters.COMMAND
                & (filters.TEXT | filters.PHOTO | filters.Document.ALL),
                handle_budget,
            )
        )
    return application


def run() -> None:
    config = load_bot_config()
    logging.basicConfig(level=config.log_level)
    budget_config = load_budget_config()
    budget = build_budget(budget_config) if budget_config is not None else None
    application = build_application(config.telegram_bot_token, config.test_chat_id, budget)
    application.run_polling(allowed_updates=["message", "callback_query"])
