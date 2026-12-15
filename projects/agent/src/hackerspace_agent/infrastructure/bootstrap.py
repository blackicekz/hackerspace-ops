import asyncio
import logging
import re
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from telegram import Message, Update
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
from hackerspace_agent.infrastructure.config import (
    EventConfig,
    load_bot_config,
    load_budget_config,
    load_event_config,
)
from hackerspace_agent.infrastructure.event_intake import TelegramEventIntake
from hackerspace_agent.infrastructure.event_runtime import build_events
from hackerspace_agent.infrastructure.event_telegram import TelegramEventApproval
from hackerspace_agent.resources import RESOURCES_SCREEN


def build_application(
    token: str,
    test_chat_id: int,
    budget: TelegramBudget | None = None,
    events: TelegramEventApproval | None = None,
    event_intake: TelegramEventIntake | None = None,
    *,
    event_config: EventConfig | None = None,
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
        if event_config is not None and events is not None:
            workers.append(asyncio.create_task(events.run_scheduled(application.bot)))
        trace("telegram.initialized", budget="enabled" if budget else "disabled")

    async def on_stop(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    builder.post_init(on_start).post_stop(on_stop)
    application = builder.build()
    if event_config is not None:
        events, event_intake, upcoming_events = build_events(event_config, application.bot)

        async def show_events(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
            message = update.message
            if message is None or message.from_user is None or message.from_user.is_bot:
                return
            meetings = upcoming_events()
            if not meetings:
                await message.reply_text("В календаре бота пока нет ближайших событий.")
                return
            almaty = ZoneInfo("Asia/Almaty")
            lines = [
                f"{event.starts_at.astimezone(almaty):%d.%m %H:%M} · {event.title}\n"
                f"{event.venue} · {event.participation_label}"
                for event in meetings[:5]
            ]
            await message.reply_text("Ближайшие события из календаря бота\n\n" + "\n\n".join(lines))

        application.add_handler(
            CommandHandler(
                "events",
                show_events,
                filters.ChatType.PRIVATE | filters.Chat(event_config.resident_chat_id),
            )
        )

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
    if events is not None:

        async def event_approval(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            await events.handle(update, context.bot)

        application.add_handler(
            CallbackQueryHandler(
                event_approval,
                pattern=(
                    r"^event:(?:(author|admin|edit|change|withdraw):[a-zA-Z0-9_-]{1,32}:[1-9][0-9]*"
                    r"|(ma|mw|mc):[a-zA-Z0-9_-]{1,32}:[0-9a-f]{12}"
                    r"|ms:[a-zA-Z0-9_-]{1,32}:[1-9][0-9]*-[0-9]{1,2})$"
                ),
            )
        )
    if event_intake is not None:
        active_intake = event_intake

        class EventReplyFilter(filters.MessageFilter):
            def filter(self, message: Message) -> bool:
                return active_intake.matches(message)

        async def start_event(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            message = update.message
            if message is not None:
                text = " ".join(context.args or [])
                parent = message.reply_to_message
                if parent is not None and parent.forward_origin is not None:
                    source = parent.text or parent.caption or ""
                    text = "\n\n".join(part for part in (source, text) if part)
                await event_intake.start(message, context.bot, text)

        async def reply_event(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if update.message is not None:
                await event_intake.reply(update.message, context.bot)

        application.add_handler(CommandHandler("event", start_event, filters.ChatType.PRIVATE))
        application.add_handler(
            MessageHandler(
                filters.ChatType.PRIVATE
                & (filters.TEXT | filters.PHOTO | filters.CaptionRegex(r"."))
                & ~filters.COMMAND
                & EventReplyFilter(),
                reply_event,
            )
        )
    if event_config is not None:
        event_chats = filters.ChatType.PRIVATE | filters.Chat(event_config.resident_chat_id)

        class UpcomingQuestionFilter(filters.MessageFilter):
            def filter(self, message: Message) -> bool:
                text = (message.text or "").strip()
                if message.chat.type != "private":
                    bot = message.get_bot()
                    mention = f"@{bot.username}"
                    if not text.casefold().startswith(mention.casefold() + " "):
                        return False
                    text = text[len(mention) :].strip()
                return (
                    re.fullmatch(
                        r"(?:какие (?:у нас )?(?:будут |ближайшие )?(?:события|мероприятия)"
                        r"(?: (?:будут|предстоят|планируются))?"
                        r"|(?:что|какие планы) (?:у нас )?по мероприятиям"
                        r"|(?:покажи |назови )?ближайшие (?:события|мероприятия))[?!.]*",
                        text,
                        re.IGNORECASE,
                    )
                    is not None
                )

        application.add_handler(
            MessageHandler(event_chats & filters.TEXT & UpcomingQuestionFilter(), show_events)
        )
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

    if event_intake is not None or budget is not None:

        async def handle_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if (
                event_intake is not None
                and update.message is not None
                and await event_intake.route_group(update.message, context.bot)
            ):
                return
            if budget is not None:
                await budget.handle_group(update, context.bot)

        application.add_handler(
            MessageHandler(
                filters.ChatType.GROUPS
                & ~filters.COMMAND
                & (filters.TEXT | filters.PHOTO | filters.CaptionEntity("mention") | filters.REPLY),
                handle_group,
            )
        )

        async def handle_private(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if (
                event_intake is not None
                and update.message is not None
                and await event_intake.route_private(update.message, context.bot)
            ):
                return
            if budget is not None:
                await handle_budget(update, context)

        application.add_handler(
            MessageHandler(
                filters.ChatType.PRIVATE
                & ~filters.COMMAND
                & (filters.TEXT | filters.PHOTO | filters.Document.ALL),
                handle_private,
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
    application = build_application(
        config.telegram_bot_token, config.test_chat_id, budget, event_config=load_event_config()
    )
    trace("telegram.polling_start", budget="enabled" if budget else "disabled")
    application.run_polling(allowed_updates=["message", "callback_query", "chat_member"])
