from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from hackerspace_agent.budget_loop import BudgetLoop, Reply
from hackerspace_agent.infrastructure.fundraising import LOCAL_TZ, Fundraising
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget_journal import JournalSnapshot, JournalTransaction
from telegram import Bot

from .test_budget_loop import ScriptedModel


class FundraisingTest(IsolatedAsyncioTestCase):
    async def test_schedule_escalates_and_stops_when_rent_is_paid(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            model = ScriptedModel(*(Reply("Домовой зовёт помочь!") for _ in range(8)))
            bot = AsyncMock(spec=Bot)
            bot.send_message.side_effect = [AsyncMock(message_id=index) for index in range(1, 9)]
            december = date(2026, 12, 1)
            november = date(2026, 11, 1)
            journal = JournalSnapshot(123_456, ())
            worker = Fundraising(
                store,
                BudgetLoop(model, ()),
                -1001,
                lambda: journal,
                lambda: {november: "21Ноябрь", december: "22Декабрь"},
            )
            await worker.tick(bot, datetime(2026, 11, 30, 20, tzinfo=LOCAL_TZ))
            for day in (1, 2, 2, 5, 8, 9, 10, 11):
                await worker.tick(bot, datetime(2026, 12, day, 12, tzinfo=LOCAL_TZ))
            self.assertEqual(7, bot.send_message.await_count)
            texts = [call.args[1] for call in bot.send_message.await_args_list]
            self.assertIn("Отчёт за 11.2026", texts[0])
            self.assertIn("Последний день", texts[4])
            self.assertIn("Тревога", texts[5])
            self.assertTrue(all("123 456 ₸" in post for post in texts))
            rent = JournalTransaction(
                date(2026, 12, 11),
                (
                    "11.12.2026",
                    "Аренда",
                    "Расход",
                    650_000,
                    -650_000,
                    "22Декабрь",
                    "Регулярные платежи",
                    "Факт",
                    "",
                ),
            )
            journal = JournalSnapshot(123_456, (rent,))
            await worker.tick(bot, datetime(2026, 12, 12, 12, tzinfo=LOCAL_TZ))
            self.assertEqual(7, bot.send_message.await_count)
            await worker.publish(bot, date(2026, 12, 12), manual=True)
            self.assertEqual(8, bot.send_message.await_count)
            self.assertEqual(8, len(store.group_context(-1001, "fundraising")))
