import logging
from hashlib import sha256
from typing import Protocol
from zoneinfo import ZoneInfo

from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetTurn
from hackerspace_backend.domain.budget_payment import ReceiptStatus
from telegram import Bot, Message, Update
from telegram.error import TelegramError

from hackerspace_agent.budget_loop import BudgetLoop, Json, Outcome, Request
from hackerspace_agent.infrastructure.budget_bridge import BudgetBridge

_LOG = logging.getLogger(__name__)
_NOTICE = (
    "Для учёта бюджета бот передаёт текст и приложенные квитанции в OpenAI Codex. "
    "Сведения о платежах сохраняются в журнале спейса. "
    "Если согласны, отправьте /budget_accept, затем пришлите сообщение или чек."
)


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
    ) -> None:
        self._budget = budget
        self._store = store
        self._loop = loop
        self._receipts = receipts
        self._resident_chat_id = resident_chat_id
        self._accountant_id = accountant_id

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
        reply = await message.reply_text(
            f"Выбран платёж {case.payment.id}, {case.payment.claimed_amount} ₸ "
            f"от {case.evidence.paid_on:%d.%m.%Y}. Ответьте на это сообщение с решением."
        )
        self._store.bind_message(_reference(reply.chat_id, reply.message_id), case.payment.id)

    async def handle(self, update: Update, bot: Bot) -> None:
        message = update.message
        if message is None or message.chat.type != "private":
            return
        sender = message.from_user
        if sender is None or sender.is_bot:
            return

        if not self._store.has_provider_notice(sender.id):
            await message.reply_text(_NOTICE)
            return

        source = _reference(message.chat_id, message.message_id)
        target = self._store.payment_for_message(source)
        if target is None and message.reply_to_message is not None:
            target = self._store.payment_for_message(
                _reference(message.chat_id, message.reply_to_message.message_id)
            )
        if target is None and message.reply_to_message is None and message.text:
            target = self._store.unambiguous_claim_for_actor(sender.id)
        username = sender.username
        try:
            membership = await bot.get_chat_member(self._resident_chat_id, sender.id)
            resident = membership.status in {"creator", "administrator", "member"} or bool(
                membership.status == "restricted" and getattr(membership, "is_member", False)
            )
            self._store.observe_telegram_identity(sender.id, username, resident=resident)
        except TelegramError:
            _LOG.info("Resident chat membership lookup was unavailable")
            resident = False

        try:
            receipt, fingerprint = await self._extract(message, bot)
        except TelegramError:
            receipt, fingerprint = {"status": "unavailable"}, None
        bridge = BudgetBridge(
            self._budget,
            BudgetTurn(
                sender.id,
                source,
                resident,
                target,
                message.date.astimezone(ZoneInfo("Asia/Almaty")).date(),
                f"@{username}" if username else sender.full_name,
            ),
            attachment=receipt,
            attachment_fingerprint=fingerprint,
        )
        result = await self._loop.run(
            Request(message.text or message.caption or "", receipt), bridge
        )
        if bridge.payment_id is not None:
            self._store.bind_message(source, bridge.payment_id)
        await self.deliver_notifications(bot)
        reply = await message.reply_text(result.reply)
        if bridge.payment_id is not None:
            self._store.bind_message(_reference(reply.chat_id, reply.message_id), bridge.payment_id)
        if (
            bridge.payment_id is not None
            and sender.id != self._accountant_id
            and any(
                exchange.call.name in {"record_claim", "record_allocation"}
                and exchange.result.outcome is Outcome.OK
                for exchange in result.exchanges
            )
        ):
            await self._send_accountant_card(bot, source, bridge.payment_id)

    async def _send_accountant_card(self, bot: Bot, source: str, payment_id: str) -> None:
        if self._store.has_accountant_card(source):
            return
        payment = self._store.get(payment_id).payment
        if payment.decision.status is not ReceiptStatus.CLAIMED:
            return
        lines = payment.candidate or payment.agreed
        summary = "\n".join(
            f"{'Взнос' if line.purpose == 'contribution' else 'Донат'}: {line.amount} ₸"
            for line in lines
        )
        try:
            card = await bot.send_message(
                self._accountant_id,
                f"Заявлен платёж {payment.claimed_amount} ₸. Платёж {payment.id}.\n"
                f"{summary}\nОтветьте на эту карточку, чтобы указать, поступили ли деньги.",
            )
        except TelegramError:
            _LOG.warning("Budget accountant card delivery failed")
            return
        self._store.record_accountant_card(
            source, _reference(card.chat_id, card.message_id), payment_id
        )

    async def _extract(
        self, message: Message, bot: Bot
    ) -> tuple[dict[str, Json] | None, str | None]:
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
            return {"status": "unsupported_attachment"}, None
        else:
            return None, None
        attachment = await bot.get_file(file_id)
        content = await attachment.download_as_bytearray()
        return await self._receipts.extract(bytes(content), media_type), sha256(content).hexdigest()

    async def deliver_notifications(self, bot: Bot) -> None:
        for notification in self._store.notifications(pending_only=True):
            case = f" · платёж {notification.payment_id}" if notification.payment_id else ""
            try:
                await bot.send_message(
                    notification.destination,
                    f"Бюджет: {notification.reason.value} · {notification.source_ref}{case}",
                )
            except TelegramError:
                _LOG.warning("Budget notification delivery failed")
                continue
            self._store.mark_notification_delivered(notification.source_ref)
