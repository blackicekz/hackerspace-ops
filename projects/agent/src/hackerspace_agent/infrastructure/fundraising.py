import asyncio
import logging
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.fundraising import FundraisingBudget
from telegram import Bot
from telegram.error import TelegramError

from hackerspace_agent.budget_loop import BudgetLoop, Json, Request
from hackerspace_agent.budget_trace import trace
from hackerspace_agent.infrastructure.telegram_markdown import send_markdown

LOCAL_TZ = ZoneInfo("Asia/Almaty")


def money(value: Decimal) -> str:
    return format(value.normalize(), ",f").replace(",", "\u202f").replace(".", ",") + " ₸"


class Fundraising:
    def __init__(
        self,
        store: SqliteBudgetStore,
        loop: BudgetLoop,
        chat_id: int,
        budget: FundraisingBudget,
    ) -> None:
        self._store = store
        self._loop = loop
        self._chat_id = chat_id
        self._budget = budget
        self._lock = asyncio.Lock()

    async def run(self, bot: Bot) -> None:
        while True:
            try:
                await self.tick(bot, datetime.now(LOCAL_TZ))
            except (OSError, TelegramError, ValueError) as error:
                trace("fundraising.error", level=logging.WARNING, error=error)
            await asyncio.sleep(300)

    async def tick(self, bot: Bot, now: datetime) -> None:
        today = now.date()
        if today.day == monthrange(today.year, today.month)[1]:
            if now.hour >= 20:
                await self.publish(bot, today, monthly=True)
            return
        previous_end = today.replace(day=1) - timedelta(days=1)
        included = self._store.group_publication_exists(
            self._chat_id, f"monthly-appeal:{previous_end:%Y-%m}"
        )
        if now.hour >= 12 and today.day in {2 if included else 1, 5, 8, *range(9, 32)}:
            await self.publish(bot, today)

    async def publish_manual(self, bot: Bot, today: date, *, actor_id: int) -> bool:
        return await self._publish(bot, today, manual_actor_id=actor_id)

    async def publish(self, bot: Bot, today: date, *, monthly: bool = False) -> bool:
        return await self._publish(bot, today, monthly=monthly)

    async def _publish(
        self, bot: Bot, today: date, *, monthly: bool = False, manual_actor_id: int | None = None
    ) -> bool:
        async with self._lock:
            slot = f"monthly:{today:%Y-%m}" if monthly else f"appeal:{today}"
            if manual_actor_id is None:
                if self._store.group_publication_exists(self._chat_id, slot):
                    return False
                facts = await asyncio.to_thread(self._budget.scheduled, today, monthly=monthly)
            else:
                facts = await asyncio.to_thread(
                    self._budget.manual, today, actor_id=manual_actor_id
                )
            if (
                not monthly
                and manual_actor_id is None
                and today.day >= 9
                and (facts.rent_covered or not facts.has_period_label)
            ):
                return False
            body = ""
            if facts.monthly is not None:
                body = (
                    f"Отчёт за {facts.month:%m.%Y}\n"
                    f"Приходы: {money(facts.monthly.income)} · "
                    f"расходы: {money(facts.monthly.expenses)}\n"
                    f"Итог месяца: {money(facts.monthly.net)}\n\n"
                )
            urgency = "обычная"
            if not facts.rent_covered and not monthly:
                if facts.has_period_label and today.day >= 10:
                    urgency = "критическая, аренду нужно закрыть срочно"
                elif facts.has_period_label and today.day == 9:
                    urgency = "высокая, сегодня последний день до 10-го"
            include_appeal = not monthly or not facts.next_rent_covered
            suffix_at = len(body)
            if include_appeal:
                context: dict[str, Json] = {
                    "fundraising_post": True,
                    "urgency": urgency,
                    "previous_appeals": list(
                        self._store.group_context(self._chat_id, "fundraising")
                    ),
                    "monthly_report": monthly,
                    "rent_covered": facts.next_rent_covered if monthly else facts.rent_covered,
                }
                creative = await self._loop.compose_short_reply(
                    Request("Напиши оригинальный призыв поддержать аренду от имени домового."),
                    context,
                )
                if not creative or any(char.isdigit() for char in creative):
                    openings = (
                        "Домовой вылез из-под верстака с просьбой поддержать спейс.",
                        "Ведомость шелестит, верстак волнуется. Поддержим спейс?",
                        "Кто собирался внести взнос, самое время. Спасибо от домового!",
                    )
                    creative = openings[today.toordinal() % len(openings)]
                heading = (
                    "Тревога: срочно собираем на аренду!\n"
                    if urgency.startswith("критическая")
                    else "Последний день до 10-го: пора закрывать аренду!\n"
                    if urgency.startswith("высокая")
                    else ""
                )
                upcoming = " следующего месяца" if monthly else ""
                body += creative
                suffix_at = len(body)
                body += (
                    f"\n\n{heading}На аренду нужно {money(facts.rent_target)} "
                    f"до 10-го числа{upcoming}.\n"
                )
            footer = f"Текущий баланс спейса: {money(facts.balance)}."
            if include_appeal and len((body + footer).encode("utf-16-le")) > 6000:
                suffix = body[suffix_at:]
                budget = 5998 - len((footer + suffix).encode("utf-16-le"))
                prefix = body[:suffix_at].encode("utf-16-le")[:budget]
                body = prefix.decode("utf-16-le", errors="ignore").rstrip() + "…" + suffix
            post = body + footer
            message = await send_markdown(bot.send_message, post, self._chat_id)
            self._store.record_group_context(
                self._chat_id,
                message.message_id,
                "assistant",
                post,
                slot if manual_actor_id is None else None,
            )
            if include_appeal:
                self._store.record_group_context(
                    self._chat_id,
                    message.message_id,
                    "fundraising",
                    post,
                    f"monthly-appeal:{today:%Y-%m}" if monthly else None,
                )
            return True
