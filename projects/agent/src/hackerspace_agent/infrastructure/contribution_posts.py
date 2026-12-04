import asyncio
import logging
from collections.abc import Callable
from decimal import Decimal

from hackerspace_backend.adapters.budget_sheets import payment_row_note
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import BudgetCase
from hackerspace_backend.domain.budget_payment import Purpose
from telegram import Bot, MessageEntity
from telegram.error import TelegramError

from hackerspace_agent.budget_loop import BudgetLoop, Request
from hackerspace_agent.budget_trace import trace


def _money(value: Decimal | int) -> str:
    whole, _, fraction = f"{Decimal(value):,f}".partition(".")
    decimals = fraction.rstrip("0")
    return whole.replace(",", "\u202f") + (f",{decimals}" if decimals else "")


class ContributionPosts:
    def __init__(
        self,
        store: SqliteBudgetStore,
        loop: BudgetLoop,
        chat_id: int,
        read_publication: Callable[[], tuple[frozenset[str], Decimal]],
    ) -> None:
        self._store = store
        self._loop = loop
        self._chat_id = chat_id
        self._read_publication = read_publication

    def queue(self, case: BudgetCase) -> None:
        if any(decision.status == "claimed" for decision in case.payment.decisions) and any(
            line.purpose is Purpose.CONTRIBUTION for line in case.payment.factual_lines
        ):
            self._store.queue_contribution_post(case.payment.id)

    async def run(self, bot: Bot) -> None:
        while True:
            try:
                await self.deliver(bot)
            except (OSError, ValueError, TelegramError) as error:
                trace("contribution_post.error", level=logging.WARNING, error=error)
            await asyncio.sleep(10)

    async def deliver(self, bot: Bot) -> None:
        pending = self._store.pending_contribution_posts()
        if not pending:
            return
        notes, balance = await asyncio.to_thread(self._read_publication)
        for case in pending:
            payment = case.payment
            lines = payment.factual_lines
            expected = {
                payment_row_note(payment.id, index, line.amount, line.period, line.purpose)
                for index, line in enumerate(lines)
                if line.period is not None
            }
            contribution = sum(
                line.amount for line in lines if line.purpose is Purpose.CONTRIBUTION
            )
            if not contribution or not expected.issubset(notes):
                continue
            try:
                member = await bot.get_chat_member(self._chat_id, case.submitted_by)
            except TelegramError as error:
                trace("contribution_post.membership_error", level=logging.WARNING, error=error)
                continue
            if member.status not in {"creator", "administrator", "member"} and not getattr(
                member, "is_member", False
            ):
                self._store.claim_contribution_post(payment.id)
                continue
            greeting = await self._loop.compose_short_reply(
                Request("Напиши одну короткую радостную фразу домового для чата резидентов."),
                {"public_contribution_celebration": True},
            )
            if not greeting or any(char.isdigit() for char in greeting):
                greeting = "Домовой радуется и сердечно благодарит за поддержку!"
            name = f"@{member.user.username}" if member.user.username else member.user.full_name
            text = (
                f"{name}, спасибо за взнос в {_money(contribution)} ₸! "
                f"{greeting[:250]}\nНа балансе спейса — {_money(balance)} ₸."
            )
            mention = MessageEntity(
                MessageEntity.TEXT_LINK,
                offset=0,
                length=len(name.encode("utf-16-le")) // 2,
                url=f"tg://user?id={case.submitted_by}",
            )
            if not self._store.claim_contribution_post(payment.id):
                continue
            try:
                await bot.send_message(self._chat_id, text, entities=[mention])
            except TelegramError as error:
                trace(
                    "contribution_post.delivery_error",
                    level=logging.WARNING,
                    payment=payment.id,
                    error=error,
                )
                continue
            trace("contribution_post.delivered", payment=payment.id)
