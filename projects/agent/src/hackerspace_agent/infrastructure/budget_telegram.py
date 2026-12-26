import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from hashlib import sha256
from re import IGNORECASE, escape, sub
from subprocess import SubprocessError
from time import monotonic
from typing import Protocol
from zoneinfo import ZoneInfo

from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetTurn
from hackerspace_backend.domain.budget_payment import Payment, ReceiptStatus
from telegram import (
    Bot,
    ChatMember,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Message,
    MessageEntity,
    MessageOriginUser,
    Update,
)
from telegram.constants import ChatAction
from telegram.error import BadRequest, TelegramError

from hackerspace_agent.adapters.receipt_images import receipt_photo
from hackerspace_agent.budget_loop import BudgetLoop, ChatMessage, Exchange, Json, Outcome, Request
from hackerspace_agent.budget_trace import correlate, trace
from hackerspace_agent.infrastructure.budget_analytics import BudgetAnalytics
from hackerspace_agent.infrastructure.budget_bridge import BudgetBridge
from hackerspace_agent.infrastructure.budget_group import GroupBudgetBridge
from hackerspace_agent.infrastructure.contribution_posts import ContributionPosts
from hackerspace_agent.infrastructure.fundraising import LOCAL_TZ, Fundraising
from hackerspace_agent.infrastructure.telegram_markdown import send_markdown

_LOG = logging.getLogger(__name__)
_NOTICE = (
    "Для учёта бюджета бот передаёт текст и приложенные квитанции в OpenAI Codex. "
    "Сведения о платежах сохраняются в журнале спейса. "
    "Если согласны, отправьте /budget_accept, затем пришлите сообщение или чек."
)


@asynccontextmanager
async def _typing(bot: Bot, chat_id: int) -> AsyncIterator[None]:
    async def pulse() -> None:
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            except TelegramError:
                _LOG.debug("Telegram typing indicator was unavailable")
            await asyncio.sleep(4)

    task = asyncio.create_task(pulse())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _merge_history(messages: tuple[tuple[str, str], ...]) -> tuple[ChatMessage, ...]:
    history: list[ChatMessage] = []
    for role, text in messages:
        if history and history[-1].role == role:
            text = history.pop().text + "\n" + text
        history.append(ChatMessage(role, text))
    return tuple(history)


def _contribution_month(exchanges: tuple[Exchange, ...]) -> str | None:
    return next(
        (
            month
            for exchange in reversed(exchanges)
            if exchange.call.name == "read_monthly_contributions"
            and exchange.result.outcome is Outcome.OK
            and isinstance(month := exchange.result.data.get("month"), str)
        ),
        None,
    )


def _receipt_progress(payment: Payment, journal: str | None = None) -> str:
    decision = payment.decision
    if decision.status is ReceiptStatus.NOT_RECEIVED:
        return "Получение: не подтверждено."
    if decision.status is ReceiptStatus.CLAIMED:
        allocation = "согласовано" if payment.agreed else "не согласовано"
        return f"Получение: ожидает подтверждения.\nРазнесение: {allocation}."
    amount = f"{payment.cash_amount:,}".replace(",", "\u202f")
    received = f"Получено: {amount} ₸"
    if decision.received_on is not None:
        received += f" ({decision.received_on:%d.%m.%Y})"
    if not payment.factual_lines:
        return (
            f"{received}.\nРазнесение: нужно уточнить.\n"
            "Журнал: без разнесения бот не выгружает строку «Факт»."
        )
    return f"{received}.\nРазнесение: согласовано.\n{journal or 'Запись в журнале не проверена.'}"


def _receipt_updates(exchanges: tuple[Exchange, ...]) -> tuple[tuple[str, ...], int]:
    cases: dict[str, None] = {}
    missing: set[str] = set()
    for exchange in exchanges:
        if exchange.result.outcome is not Outcome.OK:
            continue
        data = exchange.result.data
        if exchange.call.name in {
            "confirm_receipt",
            "mark_not_received",
            "record_known_receipt",
            "record_allocation",
        } and isinstance(case_id := data.get("case_id"), str):
            cases[case_id] = None
        elif exchange.call.name == "confirm_receipts" and isinstance(
            rows := data.get("results"), list
        ):
            for row in rows:
                if isinstance(row, dict) and isinstance(case_id := row.get("case_id"), str):
                    if row.get("status") == "not_found":
                        missing.add(case_id)
                    else:
                        cases[case_id] = None
    return tuple(cases), len(missing)


class ReceiptReader(Protocol):
    async def extract(self, content: bytes, media_type: str) -> dict[str, Json]: ...


def _reference(chat_id: int, message_id: int) -> str:
    return f"telegram:{chat_id}:{message_id}"


class TelegramBudget:
    def __init__(
        self,
        budget: Budget,
        store: SqliteBudgetStore,
        loop: BudgetLoop,
        receipts: ReceiptReader,
        resident_chat_id: int,
        accountant_id: int,
        *,
        group_loop: BudgetLoop | None = None,
        analytics_enabled: bool = False,
        contribution_posts: ContributionPosts | None = None,
        fundraising: Fundraising | None = None,
        fundraising_enabled: bool = False,
        administrator_id: int | None = None,
        journal_has_payment: Callable[[Payment], bool] | None = None,
    ) -> None:
        self._budget = budget
        self._store = store
        self._loop = loop
        self._receipts = receipts
        self._resident_chat_id = resident_chat_id
        self._accountant_id = accountant_id
        self._group_loop = group_loop
        self._analytics = BudgetAnalytics() if analytics_enabled else None
        self.contribution_posts = contribution_posts
        self.fundraising = fundraising
        self.fundraising_enabled = fundraising_enabled
        self._administrator_id = administrator_id
        self._journal_has_payment = journal_has_payment

    async def request_fundraising(self, update: Update, bot: Bot) -> None:
        message = update.message
        if not message or not message.from_user or message.from_user.is_bot:
            return
        if message.chat.type != "private" and message.chat_id != self._resident_chat_id:
            return
        if message.from_user.id not in {self._administrator_id, self._accountant_id}:
            return
        if self.fundraising is None:
            await message.reply_text("Не могу прочитать бюджет и опубликовать сбор.")
            return
        try:
            await self.fundraising.publish(bot, datetime.now(LOCAL_TZ).date(), manual=True)
        except (OSError, TelegramError, ValueError) as error:
            trace("fundraising.manual_error", level=logging.WARNING, error=error)
            await message.reply_text("Не удалось опубликовать сбор.")
            return
        if message.chat.type == "private":
            await message.reply_text("Призыв опубликован в чате резидентов.")

    async def accept_notice(self, update: Update) -> None:
        message = update.message
        if message is None or message.chat.type != "private" or message.from_user is None:
            return
        self._store.accept_provider_notice(message.from_user.id)
        await message.reply_text("Можно прислать квитанцию или сообщение о платеже.")

    async def select_case(self, update: Update, bot: Bot, payment_id: str | None) -> None:
        message = update.message
        if message is None or message.chat.type != "private":
            return
        sender = message.from_user
        if sender is None or sender.is_bot:
            return
        turn = BudgetTurn(sender.id, _reference(message.chat_id, message.message_id))
        try:
            if payment_id is None:
                candidates = self._budget.accountant_cases(turn)
                if not candidates:
                    await message.reply_text("Заявленных платежей пока нет.")
                    return
                choices = "\n".join(
                    f"{case.evidence.paid_on:%d.%m.%Y} · {case.payment.claimed_amount} ₸ · "
                    f"заявитель {case.submitted_by} · /budget_case {case.payment.id}"
                    for case in candidates
                )
                await message.reply_text(f"Выберите платёж по его номеру:\n{choices}")
                return
            case = self._budget.select_accountant_case(turn, payment_id)
        except PermissionError:
            await self.deliver_notifications(bot)
            await message.reply_text("Эта операция доступна бухгалтеру.")
            return
        except KeyError:
            await message.reply_text("Платёж с таким номером не найден.")
            return
        journal = None
        if self._journal_has_payment is not None and case.payment.factual_lines:
            try:
                published = await asyncio.to_thread(self._journal_has_payment, case.payment)
                journal = (
                    "Строки «Факт» найдены в журнале."
                    if published
                    else "Строки «Факт» пока не найдены в журнале."
                )
            except (OSError, ValueError, KeyError) as error:
                trace("telegram.receipt_journal_check_error", level=logging.WARNING, error=error)
                journal = "Не удалось проверить журнал."
        reply = await message.reply_text(
            f"Выбран платёж {case.payment.id}, {case.payment.claimed_amount} ₸ "
            f"от {case.evidence.paid_on:%d.%m.%Y}.\n{_receipt_progress(case.payment, journal)}\n"
            "Для уточнения ответьте на это сообщение."
        )
        self._store.bind_message(_reference(reply.chat_id, reply.message_id), case.payment.id)

    async def _member_count(self, bot: Bot) -> int:
        try:
            return await bot.get_chat_member_count(self._resident_chat_id)
        except TelegramError as error:
            raise OSError(f"Telegram membership lookup failed ({type(error).__name__})") from None

    async def _send_chart(
        self, message: Message, photo: bytes, text: str, *, quote: bool
    ) -> tuple[Message, str]:
        encoded = text.encode("utf-16-le")
        caption = (
            text
            if len(encoded) <= 2000
            else encoded[:1998].decode("utf-16-le", errors="ignore").rstrip() + "…"
        )
        try:
            reply = await send_markdown(
                message.reply_photo,
                caption,
                InputFile(photo, filename="black-ice-budget.png"),
                caption=True,
                do_quote=quote,
            )
            trace("telegram.report_photo_delivered")
            return reply, caption
        except TelegramError as error:
            trace("telegram.report_photo_error", level=logging.WARNING, error=error)
            fallback = f"{caption}\nГрафик не удалось отправить."
            return await send_markdown(message.reply_text, fallback, do_quote=quote), fallback

    def observe_resident_group(self, update: Update) -> None:
        membership = update.chat_member
        if membership is not None and membership.chat.id == self._resident_chat_id:
            self._observe_membership(membership.new_chat_member)
            return
        message = update.message
        if (
            message is not None
            and message.chat_id == self._resident_chat_id
            and message.chat.type in {"group", "supergroup"}
            and message.from_user is not None
            and not message.from_user.is_bot
        ):
            user = message.from_user
            self._store.observe_telegram_identity(user.id, user.username, resident=True)

    def _observe_membership(self, membership: ChatMember) -> bool:
        user = membership.user
        resident = membership.status in {"creator", "administrator", "member"} or (
            membership.status == "restricted" and bool(getattr(membership, "is_member", False))
        )
        if not user.is_bot:
            self._store.observe_telegram_identity(user.id, user.username, resident=resident)
        return resident and not user.is_bot

    async def _observe_accountant_references(self, message: Message, bot: Bot) -> tuple[str, ...]:
        users = set()
        for item in (message, message.reply_to_message):
            if item is None:
                continue
            origin = item.forward_origin
            if isinstance(origin, MessageOriginUser) and not origin.sender_user.is_bot:
                users.add(origin.sender_user.id)
            entities = item.entities if item.text is not None else item.caption_entities
            users.update(
                entity.user.id
                for entity in entities
                if entity.type == MessageEntity.TEXT_MENTION
                and entity.user is not None
                and not entity.user.is_bot
            )
        handles = []
        for user_id in sorted(users):
            try:
                membership = await bot.get_chat_member(self._resident_chat_id, user_id)
            except TelegramError as error:
                trace("telegram.membership_error", level=logging.WARNING, error=error)
                continue
            if self._observe_membership(membership) and membership.user.username:
                handles.append(f"@{membership.user.username}")
        return tuple(handles)

    async def handle_group(self, update: Update, bot: Bot) -> None:
        message = update.message
        if (
            self._group_loop is None
            or message is None
            or message.chat_id != self._resident_chat_id
            or message.chat.type not in {"group", "supergroup"}
            or message.from_user is None
            or message.from_user.is_bot
        ):
            return
        entities = (
            message.parse_entities([MessageEntity.MENTION])
            if message.text is not None
            else message.parse_caption_entities([MessageEntity.MENTION])
        )
        mention = f"@{bot.username}"
        tagged = any(text.casefold() == mention.casefold() for text in entities.values())
        parent = message.reply_to_message
        reply_to_bot = (
            parent is not None and parent.from_user is not None and parent.from_user.id == bot.id
        )
        consented = self._store.can_skip_provider_notice(message.from_user.id)
        if consented and message.text and message.effective_attachment is None:
            self._store.record_group_context(
                message.chat_id, message.message_id, "user", message.text[:3000]
            )
            if reply_to_bot:
                self._store.record_group_context(
                    message.chat_id, message.message_id, "reply", message.text[:3000]
                )
        if not tagged and not reply_to_bot:
            return
        path = self._store.group_reply_path(message.chat_id, parent.message_id) if parent else ()
        public_post = (
            self._store.group_assistant_message(message.chat_id, parent.message_id)
            if reply_to_bot and parent is not None and not path
            else None
        )
        if not tagged and not path and not public_post:
            await message.reply_text(
                f"Контекста этой ветки у меня нет, милый человек. "
                f"Тегни {mention} с вопросом — дальше можно отвечать реплаями.",
                do_quote=True,
            )
            return

        with correlate(_reference(message.chat_id, message.message_id)):
            trace("telegram.group_turn_start")
            private_url = f"https://t.me/{bot.username}"
            text = sub(
                escape(mention) + r"(?!\w)",
                "",
                message.text or message.caption or "",
                flags=IGNORECASE,
            ).strip()
            if message.effective_attachment is not None and not text:
                await message.reply_text(
                    f"Если это квитанция, милый человек, пришли её мне в личку: {private_url}",
                    do_quote=False,
                )
                return
            if not consented:
                await message.reply_text(
                    f"Милый человек, открой личку со мной и отправь /budget_accept. "
                    f"Ответы на вопросы в чате я готовлю с помощью OpenAI Codex. {private_url}",
                    do_quote=False,
                )
                return

            turn = BudgetTurn(
                message.from_user.id,
                _reference(message.chat_id, message.message_id),
                is_resident=True,
                local_date=message.date.astimezone(ZoneInfo("Asia/Almaty")).date(),
            )
            history = tuple(ChatMessage(role, content) for role, content, _ in path)
            if public_post is not None:
                history = (ChatMessage("assistant", public_post),)
            analytics = self._analytics.new_turn() if self._analytics else None
            bridge = GroupBudgetBridge(
                self._budget,
                turn,
                private_url,
                member_count=lambda: self._member_count(bot),
                last_contribution_month=path[-1][2] if path else None,
                analytics=analytics,
                recent_chat={
                    kind: list(
                        self._store.group_context(message.chat_id, kind, before=message.message_id)
                    )
                    for kind in ("user", "assistant", "reply", "fundraising")
                },
            )
            async with _typing(bot, message.chat_id):
                result = await self._group_loop.run(Request(text, history=history), bridge)
            if analytics and analytics.photo and result.inability is None:
                reply, delivered_text = await self._send_chart(
                    message, analytics.photo, result.reply, quote=True
                )
            else:
                delivered_text = result.reply
                reply = await send_markdown(
                    message.reply_text, delivered_text, disable_web_page_preview=True, do_quote=True
                )
            self._store.record_group_exchange(
                message.chat_id,
                parent.message_id if parent is not None and path else None,
                message.message_id,
                text,
                reply.message_id,
                delivered_text,
                contribution_month=_contribution_month(result.exchanges),
            )
            self._store.record_group_context(
                message.chat_id, reply.message_id, "assistant", delivered_text[:3000]
            )
            await self.deliver_notifications(bot)
            trace("telegram.group_reply_delivered", outcome=result.inability or "replied")

    async def handle(self, update: Update, bot: Bot) -> None:
        message = update.message
        if message is None or message.chat.type != "private":
            return
        sender = message.from_user
        if sender is None or sender.is_bot:
            return

        referenced_residents = (
            await self._observe_accountant_references(message, bot)
            if sender.id == self._accountant_id
            else ()
        )

        username = sender.username
        try:
            membership = await bot.get_chat_member(self._resident_chat_id, sender.id)
            resident = membership.status in {"creator", "administrator", "member"} or (
                membership.status == "restricted" and bool(getattr(membership, "is_member", False))
            )
            self._store.observe_telegram_identity(sender.id, username, resident=resident)
        except TelegramError as error:
            trace("telegram.membership_error", level=logging.WARNING, error=error)
            resident = False

        local_date = message.date.astimezone(LOCAL_TZ).date()
        if not self._store.can_skip_provider_notice(sender.id):
            if not resident:
                await message.reply_text(_NOTICE)
                return
            self._store.grant_provider_notice_exemptions((sender.id,), local_date)
            await message.reply_text(
                "Ты в чате резидентов, поэтому бюджетный режим включён автоматически. "
                "Для ответа бот передаёт сообщения и квитанции в OpenAI Codex. "
                "Сведения о платежах хранятся в журнале спейса."
            )

        source = _reference(message.chat_id, message.message_id)
        history = _merge_history(
            self._store.chat_history(message.chat_id, before=message.message_id)
        )
        text = message.text or message.caption or ""
        original_text = text or "[Вложение]"
        if history and history[-1].role == "user":
            text = f"{history[-1].text}\n{text}" if text else history[-1].text
            history = history[:-1]
        target = self._store.payment_for_message(source)
        if target is None and message.reply_to_message is not None:
            target = self._store.payment_for_message(
                _reference(message.chat_id, message.reply_to_message.message_id)
            )
        payment_is_hint = False
        if target is None and message.reply_to_message is None and message.text:
            target = self._store.unambiguous_claim_for_actor(sender.id)
            payment_is_hint = target is not None
        async with _typing(bot, message.chat_id):
            try:
                receipt, fingerprint, receipt_media = await self._extract(message, bot)
            except TelegramError as error:
                trace("telegram.receipt_download_error", level=logging.WARNING, error=error)
                receipt, fingerprint, receipt_media = {"status": "unavailable"}, None, None
            if self._budget.can_record_expense(sender.id) and receipt is not None:
                amount, paid_on = receipt.get("amount"), receipt.get("date")
                if (
                    receipt.get("currency") == "KZT"
                    and isinstance(amount, str)
                    and amount.isascii()
                    and amount.isdecimal()
                    and isinstance(paid_on, str)
                ):
                    try:
                        receipt_date = datetime.fromisoformat(paid_on).date()
                    except ValueError:
                        pass
                    else:
                        original_text += f"\n[Из чека: {amount} ₸, дата {receipt_date.isoformat()}]"
            self._store.record_chat_message(
                message.chat_id, message.message_id, "user", original_text
            )
            analytics = self._analytics.new_turn() if self._analytics else None
            bridge = BudgetBridge(
                self._budget,
                BudgetTurn(
                    sender.id,
                    source,
                    resident,
                    target,
                    local_date,
                    f"@{username}" if username else sender.full_name,
                    payment_is_hint=payment_is_hint,
                ),
                analytics=analytics,
                attachment=receipt,
                attachment_fingerprint=fingerprint,
                referenced_residents=referenced_residents,
                member_count=lambda: self._member_count(bot),
                last_contribution_month=self._store.last_reply_contribution_month(
                    message.chat_id, before=message.message_id
                ),
            )
            result = await self._loop.run(Request(text, receipt, history), bridge)
        payment_id = bridge.bound_payment_id
        if payment_id is not None:
            self._store.bind_message(source, payment_id)
            if receipt_media is not None and any(
                exchange.call.name == "record_claim" and exchange.result.outcome is Outcome.OK
                for exchange in result.exchanges
            ):
                self._store.bind_receipt_media(payment_id, *receipt_media)
            trace("telegram.payment_bound", payment=payment_id)
        await self.deliver_notifications(bot)
        reply_body = result.reply
        has_receipt_update = False
        if sender.id == self._accountant_id:
            case_ids, missing_cases = _receipt_updates(result.exchanges)
            has_receipt_update = bool(case_ids or missing_cases)
            if has_receipt_update:
                turn = BudgetTurn(sender.id, source)
                payments = [
                    self._budget.select_accountant_case(turn, key).payment for key in case_ids
                ]
                if len(payments) > 5:
                    confirmed = [
                        p for p in payments if p.decision.status is ReceiptStatus.CONFIRMED
                    ]
                    allocated = sum(bool(p.factual_lines) for p in confirmed)
                    summaries = [
                        f"Получение подтверждено: {len(confirmed)} из {len(payments)}.\n"
                        f"Разнесено: {allocated} из {len(confirmed)} подтверждённых.\n"
                        "Записи в журнале не проверены."
                    ]
                else:
                    summaries = [
                        (f"Платёж {payment.id}:\n" if len(payments) > 1 else "")
                        + _receipt_progress(payment)
                        for payment in payments
                    ]
                if missing_cases:
                    summaries.append(f"Платежей не найдено: {missing_cases}.")
                if result.inability is not None or (
                    result.exchanges and result.exchanges[-1].result.outcome is Outcome.CLARIFY
                ):
                    summaries.append("Последняя операция не завершена. Проверьте детали запроса.")
                reply_body = "\n\n".join(summaries)
            if self.contribution_posts:
                for case in self._store.confirmations_from(source, self._accountant_id):
                    self.contribution_posts.queue(case)
                if bridge.newly_factual_payment_id:
                    self.contribution_posts.queue(self._store.get(bridge.newly_factual_payment_id))
            await self._notify_confirmed_submitters(bot, source)
        contribution_month = _contribution_month(result.exchanges)
        if analytics and analytics.photo and result.inability is None and not has_receipt_update:
            reply, caption = await self._send_chart(
                message, analytics.photo, reply_body, quote=False
            )
            self._store.record_chat_message(
                reply.chat_id,
                reply.message_id,
                "assistant",
                caption,
                contribution_month=contribution_month,
            )
            if bridge.payment_id is not None:
                self._store.bind_message(
                    _reference(reply.chat_id, reply.message_id), bridge.payment_id
                )
        else:
            chunk_size = 2000 if len(reply_body) > 3000 else 3000
            for offset in range(0, len(reply_body), chunk_size):
                chunk = reply_body[offset : offset + chunk_size]
                reply = await send_markdown(message.reply_text, chunk)
                self._store.record_chat_message(
                    reply.chat_id,
                    reply.message_id,
                    "assistant",
                    chunk,
                    contribution_month=contribution_month,
                )
                if payment_id is not None:
                    self._store.bind_message(
                        _reference(reply.chat_id, reply.message_id), payment_id
                    )
        trace("telegram.reply_delivered", outcome=result.inability or "replied")
        if (
            payment_id is not None
            and sender.id != self._accountant_id
            and any(
                exchange.call.name in {"record_claim", "record_cash_claim", "record_allocation"}
                and exchange.result.outcome is Outcome.OK
                for exchange in result.exchanges
            )
        ):
            await self._send_accountant_card(bot, payment_id)

    async def _send_accountant_card(self, bot: Bot, payment_id: str) -> None:
        case = self._store.get(payment_id)
        payment = case.payment
        if payment.decision.status is not ReceiptStatus.CLAIMED:
            return
        lines = payment.candidate or payment.agreed
        descriptions = []
        names = self._store.resident_display_names()
        for line in lines:
            purpose = "Взнос" if line.purpose == "contribution" else "Донат"
            period = line.period.strftime("%m.%Y") if line.period else "без месяца"
            description = f"{purpose}: {line.amount} ₸ · {period}"
            beneficiary = line.resident_id
            if line.purpose == "contribution" and beneficiary not in {None, str(case.submitted_by)}:
                name = names.get(beneficiary or "")
                if name is None and beneficiary and beneficiary.isdecimal():
                    try:
                        member = await bot.get_chat_member(self._resident_chat_id, int(beneficiary))
                    except TelegramError:
                        name = "другой резидент (профиль недоступен)"
                    else:
                        name = (
                            f"@{member.user.username}"
                            if member.user.username
                            else member.user.full_name
                        )
                description += f"\nЗа кого взнос: {name or 'другой резидент'}"
            descriptions.append(description)
        summary = "\n".join(descriptions)
        keyboard = None
        version = case.confirmation_version()
        card_source = f"plan:{payment_id}:{version}"
        if any(line.period is not None for line in lines):
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Да", callback_data=f"budget:yes:{version}"),
                        InlineKeyboardButton("Нет", callback_data=f"budget:no:{version}"),
                    ]
                ]
            )
        if self._store.has_accountant_card(card_source):
            return
        method = " наличными" if case.evidence.cash_handover else ""
        reported_date = case.evidence.paid_on.strftime("%d.%m.%Y")
        intro = (
            f"Поступили ли {payment.claimed_amount} ₸{method} от {reported_date}?\n"
            "Прислал в Telegram: "
        )
        submitter = case.submitter_label or "Открыть профиль"
        payer = case.evidence.payer_label or "не указан"
        submitter_link = MessageEntity(
            MessageEntity.TEXT_LINK,
            offset=len(intro.encode("utf-16-le")) // 2,
            length=len(submitter.encode("utf-16-le")) // 2,
            url=f"tg://user?id={case.submitted_by}",
        )
        body = (
            f"{intro}{submitter}\n"
            f"Отправитель по чеку: {payer}\n"
            f"{summary}\n"
            "«Да» подтверждает сумму, дату и разнесение, если оно указано. "
            "Если данные отличаются, ответьте на карточку."
        )
        existing = self._store.accountant_card_message(payment_id)
        try:
            if existing is None:
                card, has_caption = await self._deliver_accountant_card(
                    bot, payment_id, body, submitter_link, keyboard
                )
                message_id = card.message_id
                event = "telegram.accountant_card_delivered"
            else:
                message_id, has_caption = existing
                if has_caption:
                    await bot.edit_message_caption(
                        chat_id=self._accountant_id,
                        message_id=message_id,
                        caption=body,
                        caption_entities=[submitter_link],
                        reply_markup=keyboard,
                    )
                else:
                    await bot.edit_message_text(
                        body,
                        chat_id=self._accountant_id,
                        message_id=message_id,
                        entities=[submitter_link],
                        reply_markup=keyboard,
                    )
                event = "telegram.accountant_card_updated"
        except TelegramError as error:
            trace(
                "telegram.accountant_card_error",
                level=logging.WARNING,
                payment=payment_id,
                error=error,
            )
            return
        self._store.record_accountant_card(
            card_source, self._accountant_id, message_id, payment_id, has_caption=has_caption
        )
        trace(event, payment=payment_id)

    async def _deliver_accountant_card(
        self,
        bot: Bot,
        payment_id: str,
        body: str,
        profile: MessageEntity,
        keyboard: InlineKeyboardMarkup | None,
    ) -> tuple[Message, bool]:
        media = self._store.receipt_media_for_payment(payment_id)
        # Reserve space for the result appended when the accountant decides.
        if media is not None and len(body.encode("utf-16-le")) <= 1600:
            file_id, media_type = media
            try:
                attachment = await bot.get_file(file_id)
                content = await attachment.download_as_bytearray()
                png = await asyncio.to_thread(receipt_photo, bytes(content), media_type)
                card = await bot.send_photo(
                    self._accountant_id,
                    InputFile(png, filename="receipt.png"),
                    caption=body,
                    caption_entities=[profile],
                    reply_markup=keyboard,
                )
                return card, True
            except (OSError, ValueError, SubprocessError, BadRequest) as error:
                trace("telegram.accountant_photo_error", level=logging.WARNING, error=error)
                if media_type == "application/pdf":
                    try:
                        card = await bot.send_document(
                            self._accountant_id,
                            file_id,
                            caption=body,
                            caption_entities=[profile],
                            reply_markup=keyboard,
                        )
                        return card, True
                    except BadRequest as document_error:
                        trace(
                            "telegram.accountant_document_error",
                            level=logging.WARNING,
                            error=document_error,
                        )
        card = await bot.send_message(
            self._accountant_id, body, entities=[profile], reply_markup=keyboard
        )
        return card, False

    async def handle_decision_button(self, update: Update, bot: Bot) -> None:
        query = update.callback_query
        if query is None or not isinstance(query.message, Message) or not query.data:
            return
        message = query.message
        parts = query.data.split(":", 2)
        if len(parts) != 3:
            return
        prefix, action, version = parts
        if prefix != "budget" or action not in {"yes", "no"}:
            return
        payment_id = self._store.payment_for_message(
            _reference(message.chat_id, message.message_id)
        )
        if payment_id is None:
            trace("telegram.callback_rejected", level=logging.WARNING, cause="card_not_found")
            await query.answer("Карточка платежа не найдена.", show_alert=True)
            return
        turn = BudgetTurn(
            query.from_user.id, f"telegram-callback:{query.id}", payment_id=payment_id
        )
        try:
            updated = self._budget.decide_from_plan_card(
                turn, received=action == "yes", version=version
            )
        except PermissionError:
            trace(
                "telegram.callback_rejected",
                level=logging.WARNING,
                cause="permission_denied",
                payment=payment_id,
            )
            await query.answer("Эта операция доступна бухгалтеру.", show_alert=True)
            await self.deliver_notifications(bot)
            return
        except ValueError:
            trace(
                "telegram.callback_rejected",
                level=logging.WARNING,
                cause="invalid_card_state",
                payment=payment_id,
            )
            await query.answer("Карточка устарела или платёж уже закрыт.", show_alert=True)
            return
        if updated.payment.decision.status is ReceiptStatus.NOT_RECEIVED:
            label = "Не подтверждено"
        elif updated.payment.factual_lines:
            label = "Получено, разнесение согласовано."
        else:
            label = "Получено. Нужно уточнить разнесение."
        trace(
            "telegram.callback_decided", payment=payment_id, outcome=updated.payment.decision.status
        )
        suffix = f"\n\nРезультат: {_receipt_progress(updated.payment)}"
        try:
            await query.answer(label)
            if message.caption is not None:
                caption = message.caption + suffix
                if len(caption.encode("utf-16-le")) <= 2048:
                    await query.edit_message_caption(
                        caption=caption, caption_entities=message.caption_entities
                    )
                elif updated.payment.decision.source_ref == turn.source_ref:
                    # Long captions already sent by older versions cannot fit the new status.
                    await query.edit_message_reply_markup(reply_markup=None)
                    await bot.send_message(chat_id=message.chat_id, text=suffix.strip())
            else:
                await query.edit_message_text(
                    f"{message.text or ''}{suffix}", entities=message.entities
                )
        finally:
            if (
                action == "yes"
                and self.contribution_posts
                and updated.payment.decision.source_ref == turn.source_ref
            ):
                self.contribution_posts.queue(updated)
            if action == "yes" and updated.payment.decision.source_ref.startswith(
                "telegram-callback:"
            ):
                await self._notify_confirmed_submitters(bot, updated.payment.decision.source_ref)

    async def _notify_confirmed_submitters(self, bot: Bot, source: str) -> None:
        for case in self._store.confirmations_from(source, self._accountant_id):
            payment = case.payment
            if (
                payment.decision.status is not ReceiptStatus.CONFIRMED
                or self._store.confirmation_notice_claimed(payment.id)
            ):
                continue
            with correlate(source):
                body = _receipt_progress(payment)
                if not self._store.claim_confirmation_notice(payment.id):
                    continue
                try:
                    delivered = await send_markdown(
                        bot.send_message, body[:3000], case.submitted_by
                    )
                except TelegramError as error:
                    trace(
                        "confirmation_notice.delivery_error",
                        level=logging.WARNING,
                        payment=payment.id,
                        error=error,
                    )
                    continue
                self._store.record_chat_message(
                    case.submitted_by, delivered.message_id, "assistant", body[:3000]
                )
                trace("confirmation_notice.delivered", payment=payment.id)

    async def _extract(
        self, message: Message, bot: Bot
    ) -> tuple[dict[str, Json] | None, str | None, tuple[str, str] | None]:
        if message.photo:
            file_id, media_type = message.photo[-1].file_id, "image/jpeg"
        elif message.document and message.document.mime_type in {
            "application/pdf",
            "image/jpeg",
            "image/png",
            "image/webp",
        }:
            file_id = message.document.file_id
            media_type = message.document.mime_type
            assert media_type is not None
        elif message.document:
            return {"status": "unsupported_attachment"}, None, None
        else:
            return None, None, None
        started = monotonic()
        trace("receipt.start", media_type=media_type)
        attachment = await bot.get_file(file_id)
        content = await attachment.download_as_bytearray()
        receipt = await self._receipts.extract(bytes(content), media_type)
        trace(
            "receipt.complete",
            outcome="unavailable" if receipt.get("status") == "unavailable" else "extracted",
            elapsed_ms=int((monotonic() - started) * 1000),
        )
        return receipt, sha256(content).hexdigest(), (file_id, media_type)

    async def deliver_notifications(self, bot: Bot) -> None:
        for notification in self._store.notifications(pending_only=True):
            case = f" · платёж {notification.payment_id}" if notification.payment_id else ""
            try:
                await bot.send_message(
                    notification.destination,
                    f"Бюджет: {notification.reason.value} · {notification.source_ref}{case}",
                )
            except TelegramError as error:
                trace(
                    "telegram.admin_notification_error",
                    level=logging.WARNING,
                    error=error,
                    origin=notification.source_ref,
                )
                continue
            self._store.mark_notification_delivered(notification.source_ref)
            trace(
                "telegram.admin_notification_delivered",
                origin=notification.source_ref,
                outcome=notification.reason,
            )
