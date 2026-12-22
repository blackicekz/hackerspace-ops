import asyncio
import logging
from calendar import monthrange
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget_journal import JournalSnapshot
from telegram import Bot
from telegram.error import TelegramError

from hackerspace_agent.budget_loop import BudgetLoop, Json, Request
from hackerspace_agent.budget_trace import trace
from hackerspace_agent.infrastructure.telegram_markdown import send_markdown

RENT = Decimal(650_000)
LOCAL_TZ = ZoneInfo("Asia/Almaty")


def money(value: Decimal) -> str:
    return format(value.normalize(), ",f").replace(",", "\u202f").replace(".", ",") + " ₸"


class Fundraising:
    def __init__(
        self,
        store: SqliteBudgetStore,
        loop: BudgetLoop,
        chat_id: int,
        read: Callable[[], JournalSnapshot],
        periods: Callable[[], Mapping[date, str]],
    ) -> None:
        self._store = store
        self._loop = loop
        self._chat_id = chat_id
        self._read = read
        self._periods = periods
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

    async def publish(
        self, bot: Bot, today: date, *, monthly: bool = False, manual: bool = False
    ) -> bool:
        async with self._lock:
            slot = f"monthly:{today:%Y-%m}" if monthly else f"appeal:{today}"
            if not manual and self._store.group_publication_exists(self._chat_id, slot):
                return False
            journal = await asyncio.to_thread(self._read)
            balance = Decimal(str(journal.balance))
            month = today.replace(day=1)
            label = self._periods().get(month)
            factual = tuple(row for row in journal.transactions if row.cells[7] == "Факт")
            paid = sum(
                (
                    row.exact_amount or Decimal(str(row.cells[3]))
                    for row in factual
                    if row.date <= today
                    and row.cells[1:3] == ("Аренда", "Расход")
                    and row.cells[5] == label
                    and row.cells[6] == "Регулярные платежи"
                ),
                Decimal(0),
            )
            remaining = max(Decimal(0), RENT - paid)
            covered = paid >= RENT or balance >= remaining
            if not monthly and not manual and today.day >= 9 and (covered or label is None):
                return False
            body = ""
            if monthly:
                movements = [
                    (row.cells[2], row.exact_amount or Decimal(str(row.cells[3])))
                    for row in factual
                    if month <= row.date <= today
                ]
                income = sum((amount for kind, amount in movements if kind == "Приход"), Decimal(0))
                expenses = sum(
                    (amount for kind, amount in movements if kind == "Расход"), Decimal(0)
                )
                body = (
                    f"Отчёт за {month:%m.%Y}\n"
                    f"Приходы: {money(income)} · расходы: {money(expenses)}\n"
                    f"Итог месяца: {money(income - expenses)}\n\n"
                )
            urgency = "обычная"
            if not covered and not monthly:
                if label is not None and today.day >= 10:
                    urgency = "критическая, аренду нужно закрыть срочно"
                elif label is not None and today.day == 9:
                    urgency = "высокая, сегодня последний день до 10-го"
            include_appeal = not monthly or balance < RENT
            suffix_at = len(body)
            if include_appeal:
                context: dict[str, Json] = {
                    "fundraising_post": True,
                    "urgency": urgency,
                    "previous_appeals": list(
                        self._store.group_context(self._chat_id, "fundraising")
                    ),
                    "monthly_report": monthly,
                    "rent_covered": covered if not monthly else balance >= RENT,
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
                body += f"\n\n{heading}На аренду нужно 650 000 ₸ до 10-го числа{upcoming}.\n"
            footer = f"Текущий баланс спейса: {money(balance)}."
            if include_appeal and len((body + footer).encode("utf-16-le")) > 6000:
                suffix = body[suffix_at:]
                budget = 5998 - len((footer + suffix).encode("utf-16-le"))
                prefix = body[:suffix_at].encode("utf-16-le")[:budget]
                body = prefix.decode("utf-16-le", errors="ignore").rstrip() + "…" + suffix
            post = body + footer
            message = await send_markdown(bot.send_message, post, self._chat_id)
            self._store.record_group_context(
                self._chat_id, message.message_id, "assistant", post, None if manual else slot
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
