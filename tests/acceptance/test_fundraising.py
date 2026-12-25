from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from hackerspace_agent.budget_loop import BudgetLoop, Reply
from hackerspace_agent.infrastructure.budget_telegram import TelegramBudget
from hackerspace_agent.infrastructure.fundraising import LOCAL_TZ, Fundraising
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetRoles
from hackerspace_backend.application.budget_journal import JournalSnapshot, JournalTransaction
from hackerspace_backend.application.fundraising import FundraisingBudget
from telegram import Bot

from .test_budget_loop import ScriptedModel
from .test_budget_telegram import TestIds, TestReceiptReader, private_update


class FundraisingTest(IsolatedAsyncioTestCase):
    async def test_backend_amounts_and_manual_auth_also_apply_to_telegram(self) -> None:
        today = date(2026, 12, 31)
        month = today.replace(day=1)

        def row(
            kind: str, name: str, amount: int, status: str, day: date = today
        ) -> JournalTransaction:
            return JournalTransaction(
                day,
                ("", name, kind, amount, amount, "22Декабрь", "Регулярные платежи", status),
            )

        read = Mock(
            return_value=JournalSnapshot(
                300_000,
                (
                    row("Расход", "Аренда", 350_000, "Факт"),
                    row("Приход", "Взнос", 500_000, "Факт"),
                    row("Расход", "План", 50_000, "План"),
                    row("Приход", "Старый взнос", 70_000, "Факт", date(2026, 11, 30)),
                ),
            )
        )
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            budget = Budget(store, TestIds(), store, BudgetRoles(202, 203, 204, 205), frozenset())
            report = FundraisingBudget(
                read, lambda: {month: "22Декабрь"}, budget.require_fundraising_access
            )
            for actor in (201, 205):
                with self.assertRaises(PermissionError):
                    report.manual(today, actor_id=actor)
            read.assert_not_called()
            for actor in (202, 203):
                self.assertTrue(report.manual(today, actor_id=actor).rent_covered)
            snapshot = report.scheduled(today, monthly=True)
            assert snapshot.monthly is not None
            self.assertEqual(Decimal(300_000), snapshot.balance)
            self.assertFalse(snapshot.next_rent_covered)
            self.assertEqual(
                (Decimal(500_000), Decimal(350_000), Decimal(150_000)),
                (snapshot.monthly.income, snapshot.monthly.expenses, snapshot.monthly.net),
            )
            read.reset_mock()
            model = ScriptedModel(Reply("Домовой зовёт помочь!"), Reply("Пора помочь спейсу!"))
            loop = BudgetLoop(model, ())
            worker = Fundraising(store, loop, -1001, report)
            runtime = TelegramBudget(
                budget, store, loop, TestReceiptReader(), -1001, 202, fundraising=worker
            )
            bot = AsyncMock(spec=Bot)
            await runtime.request_fundraising(private_update(1, "/fundraise", actor=205), bot)
            read.assert_not_called()
            bot.send_message.assert_not_awaited()
            bot.send_message.return_value.message_id = 50
            await runtime.request_fundraising(private_update(2, "/fundraise", actor=203), bot)
            self.assertIn("300 000 ₸", bot.send_message.await_args.args[1])
            bot.send_message.return_value.message_id = 51
            await worker.tick(bot, datetime(2026, 12, 31, 20, tzinfo=LOCAL_TZ))
            self.assertIn("Итог месяца: 150 000 ₸", bot.send_message.await_args.args[1])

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
                FundraisingBudget(
                    lambda: journal,
                    lambda: {november: "21Ноябрь", december: "22Декабрь"},
                    Budget(
                        store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset()
                    ).require_fundraising_access,
                ),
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
            await worker.publish_manual(bot, date(2026, 12, 12), actor_id=202)
            self.assertEqual(8, bot.send_message.await_count)
            self.assertEqual(8, len(store.group_context(-1001, "fundraising")))
