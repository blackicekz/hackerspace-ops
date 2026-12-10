import asyncio
import logging
from time import monotonic
from typing import Any

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from hackerspace_agent.adapters.telegram_bootstrap import (
    BUDGET_HELP_REPLY,
    BootstrapCommand,
    reply_for,
)
from hackerspace_agent.budget_trace import correlate, trace
from hackerspace_agent.infrastructure.budget_runtime import build_budget
from hackerspace_agent.infrastructure.budget_telegram import TelegramBudget
from hackerspace_agent.infrastructure.config import load_bot_config, load_budget_config
from hackerspace_agent.resources import RESOURCES_SCREEN


def build_application(
    token: str, test_chat_id: int, budget: TelegramBudget | None = None
) -> Application[Any, Any, Any, Any, Any, Any]:
    builder = ApplicationBuilder().token(token)
    workers: list[asyncio.Task[None]] = []

    async def on_start(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
        if budget is not None:
            await budget.deliver_notifications(application.bot)
            if budget.contribution_posts is not None:
                workers.append(asyncio.create_task(budget.contribution_posts.run(application.bot)))
            if budget.fundraising_enabled and budget.fundraising is not None:
                workers.append(asyncio.create_task(budget.fundraising.run(application.bot)))
        trace("telegram.initialized", budget="enabled" if budget else "disabled")

    async def on_stop(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    builder.post_init(on_start).post_stop(on_stop)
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

    async def show_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if message is None or (message.from_user is not None and message.from_user.is_bot):
            return
        if budget is not None and (
            message.chat.type == "private" or message.chat_id == test_chat_id
        ):
            await message.reply_text(BUDGET_HELP_REPLY)
        else:
            await handle(update, context)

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

    async def log_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message if isinstance(update, Update) else None
        source = f"telegram:{message.chat_id}:{message.message_id}" if message else "-"
        with correlate(source):
            trace("telegram.handler_error", level=logging.ERROR, error=context.error)

    application.add_error_handler(log_error)
    application.add_handler(CommandHandler("start", handle))
    application.add_handler(CommandHandler("help", show_help))
    application.add_handler(CommandHandler("getmyid", show_my_id))
    application.add_handler(CommandHandler("resources", show_resources))
    if budget is not None:

        async def handle_budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            message = update.effective_message
            if message is None:
                return
            with correlate(f"telegram:{message.chat_id}:{message.message_id}"):
                started = monotonic()
                trace("telegram.turn.start")
                try:
                    await budget.handle(update, context.bot)
                except Exception as error:
                    trace("telegram.turn.error", level=logging.ERROR, error=error)
                    return
                trace("telegram.turn.complete", elapsed_ms=int((monotonic() - started) * 1000))

        async def observe_resident_group(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
            budget.observe_resident_group(update)

        application.add_handler(
            MessageHandler(filters.ChatType.GROUPS, observe_resident_group), group=-1
        )
        application.add_handler(
            ChatMemberHandler(observe_resident_group, ChatMemberHandler.CHAT_MEMBER)
        )

        async def handle_group_budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            await budget.handle_group(update, context.bot)

        async def accept_budget_notice(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
            await budget.accept_notice(update)

        async def select_budget_case(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            args = context.args or []
            await budget.select_case(update, context.bot, " ".join(args) if args else None)

        async def budget_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            query = update.callback_query
            if query is not None:
                with correlate(f"telegram-callback:{query.id}"):
                    trace("telegram.callback.start")
                    try:
                        await budget.handle_decision_button(update, context.bot)
                    except Exception as error:
                        trace("telegram.callback.error", level=logging.ERROR, error=error)
                        return
                    trace("telegram.callback.complete")

        application.add_handler(
            CallbackQueryHandler(budget_button, pattern=r"^budget:(yes|no):[a-f0-9]{24}$")
        )
        application.add_handler(CommandHandler("budget_accept", accept_budget_notice))
        application.add_handler(CommandHandler("budget_case", select_budget_case))

        async def request_fundraising(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            await budget.request_fundraising(update, context.bot)

        application.add_handler(CommandHandler("fundraise", request_fundraising))
        application.add_handler(
            MessageHandler(
                filters.TEXT
                & ~filters.COMMAND
                & filters.Regex(
                    r"(?i)^\s*(?:@BlackIceGhostBot[ ,]+)?(?:попрошайничай|попроси взносы)[.!]?\s*$"
                ),
                request_fundraising,
            )
        )

        application.add_handler(
            MessageHandler(
                filters.ChatType.PRIVATE
                & ~filters.COMMAND
                & (filters.TEXT | filters.PHOTO | filters.Document.ALL),
                handle_budget,
            )
        )
        application.add_handler(
            MessageHandler(
                filters.ChatType.GROUPS
                & ~filters.COMMAND
                & (filters.TEXT | filters.CaptionEntity("mention") | filters.REPLY),
                handle_group_budget,
            )
        )
    return application


def run() -> None:
    config = load_bot_config()
    logging.basicConfig(
        level=config.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    for noisy_logger in ("httpx", "httpcore", "telegram"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)
    budget_config = load_budget_config()
    budget = build_budget(budget_config) if budget_config is not None else None
    application = build_application(config.telegram_bot_token, config.test_chat_id, budget)
    trace("telegram.polling_start", budget="enabled" if budget else "disabled")
    application.run_polling(allowed_updates=["message", "callback_query", "chat_member"])
