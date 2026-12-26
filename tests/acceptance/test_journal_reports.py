import json
import os
import unittest
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from hackerspace_agent.adapters.budget_codex import CodexBudget
from hackerspace_agent.adapters.codex_oauth import CodexOAuth
from hackerspace_agent.budget_loop import BudgetLoop, Call, Json, Outcome, Reply, Request
from hackerspace_agent.infrastructure.budget_analytics import (
    MAX_CHART_GROUPS,
    REPORT_TOOL,
    BudgetAnalytics,
)
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS
from hackerspace_agent.infrastructure.budget_group import GROUP_TOOLS, GroupBudgetBridge
from hackerspace_agent.infrastructure.budget_telegram import TelegramBudget
from hackerspace_backend.adapters.budget_sheets import GoogleSheetsJournalReader
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetRoles, BudgetTurn, ReceiptEvidence
from hackerspace_backend.application.budget_journal import JournalSnapshot, JournalView
from PIL import Image
from telegram import Bot
from telegram.error import TelegramError

from .test_budget_api import Identifiers
from .test_budget_loop import ScriptedModel
from .test_budget_telegram import TestReceiptReader, private_update

_SHEET = """
{"values":[
 ["28.11.2026","Resident","Приход",25000,25000,"21Ноябрь","Взнос","Факт",""],
 ["01.12.2026","Resident","Приход",15000,15000,"21Ноябрь","Взнос","Факт",""],
 ["30.11.2026","Аренда","Расход",40000,-40000,"21Ноябрь","Регулярные платежи","Факт",""],
 ["30.11.2026","Resident","Приход",-5000,-5000,"12Октябрь","Взнос","Факт",""],
 ["30.11.2026","Resident","Приход",40000,40000,"21Ноябрь","Взнос","План",""],
 ["30.11.2026","Private payer","Приход",90071992547409.93,90071992547409.93,
  "22Декабрь","Донат","Факт","Private memo"],
 ["","Текущий баланс","",88775]
]}
"""
_ROLES = BudgetRoles(202, 203, 204)


def _budget(path: Path, sheet: str = _SHEET) -> tuple[Budget, SqliteBudgetStore]:
    store = SqliteBudgetStore(path)
    reader = GoogleSheetsJournalReader("synthetic", lambda: "synthetic-token")

    def load() -> JournalSnapshot:
        with patch("hackerspace_backend.adapters.budget_sheets.urlopen") as open_url:
            open_url.return_value.__enter__.return_value = BytesIO(sheet.encode())
            return reader.load()

    journal = JournalView(
        load,
        store.journal_revision,
        period_labels=lambda: {date(2026, 11, 1): "21Ноябрь"},
    )
    return Budget(store, Identifiers(), store, _ROLES, frozenset({"space"}), journal=journal), store


class JournalReportTest(unittest.IsolatedAsyncioTestCase):
    async def test_private_chart_and_fallback_do_not_persist_pending_bank_hint(self) -> None:
        for photo_fails in (False, True):
            with self.subTest(photo_fails=photo_fails), TemporaryDirectory() as tmp:
                budget, store = _budget(Path(tmp) / "budget.sqlite")
                store.accept_provider_notice(201)
                claim = budget.record_assertion(
                    BudgetTurn(201, "direct-claim", True),
                    ReceiptEvidence(50_000, date(2026, 12, 2), "space"),
                )
                store.bind_message("telegram:201:301", claim.payment.id)
                chart = Call(
                    "report_journal",
                    {
                        "start": "2026-11-01",
                        "end": "2026-12-01",
                        "axis": "paid_on",
                        "chart_measure": "income_expense",
                    },
                    "chart",
                )
                route = Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "route",
                )
                model = ScriptedModel(
                    chart,
                    Reply("График."),
                    route,
                    Reply("Маршрут."),
                    route,
                    Reply("Прямой перевод."),
                )
                service = TelegramBudget(
                    budget,
                    store,
                    BudgetLoop(model, (*BUDGET_TOOLS, REPORT_TOOL)),
                    TestReceiptReader(),
                    -100123,
                    202,
                    analytics_enabled=True,
                )
                bot = AsyncMock(spec=Bot)
                bot.get_chat_member.return_value.status = "member"
                request = private_update(3, "Покажи график")
                request.message.reply_photo = AsyncMock()
                request.message.reply_photo.return_value.chat_id = 201
                request.message.reply_photo.return_value.message_id = 103
                if photo_fails:
                    request.message.reply_photo.side_effect = TelegramError(
                        "synthetic delivery failure"
                    )
                with patch(
                    "hackerspace_agent.infrastructure.budget_analytics.render_chart",
                    return_value=b"synthetic-chart",
                ):
                    await service.handle(request, bot)
                self.assertIn("payment", model.contexts[0])
                request.message.reply_photo.assert_awaited_once()
                self.assertEqual(photo_fails, request.message.reply_text.await_count == 1)
                for source in ("telegram:201:3", "telegram:201:103"):
                    self.assertIsNone(store.payment_for_message(source))
                await service.handle(private_update(4, "Другой перевод", reply_to=103), bot)
                self.assertEqual(Outcome.OK, model.received_exchanges[-1][-1].result.outcome)
                await service.handle(
                    private_update(5, "Перевод через посредника", reply_to=301), bot
                )
                self.assertEqual(
                    "direct_space_receipt", model.received_exchanges[-1][-1].result.data["reason"]
                )
                self.assertEqual((claim,), store.snapshot())

    async def test_ranks_credited_residents_after_reversals(self) -> None:
        with TemporaryDirectory() as tmp:
            entries = [
                ("@first", 50_000, "Взнос", "Факт"),
                ("@FIRST", -30_000, "Взнос", "Факт"),
                ("@second", 35_000, "Взнос", "Факт"),
                ("@third", 25_000, "Взнос", "Факт"),
                ("@fourth", 10_000, "Взнос", "Факт"),
                ("@fifth", 5_000, "Взнос", "Факт"),
                ("@sixth", 1_000, "Взнос", "Факт"),
                ("@donor", 100_000, "Донат", "Факт"),
                ("@pending", 90_000, "Взнос", "План"),
                ("Unverified name", 80_000, "Взнос", "Факт"),
            ]
            sheet = json.dumps(
                {
                    "values": [
                        [
                            "01.12.2026",
                            name,
                            "Приход",
                            amount,
                            amount,
                            "21Ноябрь",
                            purpose,
                            status,
                            "",
                        ]
                        for name, amount, purpose, status in entries
                    ]
                    + [["", "Текущий баланс", "", 0]]
                }
            )
            budget, _ = _budget(Path(tmp) / "budget.sqlite", sheet)
            for top in (3, 5):
                result = (
                    await BudgetAnalytics()
                    .new_turn()
                    .execute(
                        budget,
                        BudgetTurn(201, "ranking", True),
                        Call(
                            "report_journal",
                            {
                                "start": "2026-10-01",
                                "end": "2026-12-01",
                                "axis": "target_month",
                                "group": "resident",
                                "top": top,
                            },
                            "ranking",
                        ),
                    )
                )
                self.assertEqual(Outcome.OK, result.outcome)
                groups = result.data["groups"]
                assert isinstance(groups, list)
                self.assertEqual(
                    ["@second", "@third", "@first", "@fourth", "@fifth"][:top],
                    [group["label"] for group in groups if isinstance(group, dict)],
                )

    async def test_reports_credited_contributions_by_requested_handle(self) -> None:
        with TemporaryDirectory() as tmp:
            sheet = _SHEET.replace('"Resident"', '"@Evgenius123"').replace(
                ' ["","Текущий баланс","",88775]',
                ' ["01.12.2026","@underbird","Приход",40000,40000,'
                '"21Ноябрь","Взнос","Факт",""],'
                ' ["30.11.2026","@underbird","Приход",3000,3000,'
                '"21Ноябрь","Донат","Факт",""],'
                ' ["","Текущий баланс","",88775]',
            )
            budget, _ = _budget(Path(tmp) / "budget.sqlite", sheet)
            result = (
                await BudgetAnalytics()
                .new_turn()
                .execute(
                    budget,
                    BudgetTurn(201, "resident-comparison", True),
                    Call(
                        "report_journal",
                        {
                            "start": "2026-11-01",
                            "end": "2026-12-01",
                            "axis": "target_month",
                            "group": "resident",
                            "residents": ["@evgenius123", "@underbird", "@no_contributions"],
                        },
                        "comparison",
                    ),
                )
            )
            self.assertEqual(Outcome.OK, result.outcome)
            groups = result.data["groups"]
            assert isinstance(groups, list)
            self.assertEqual(
                {"@evgenius123": "40 000", "@underbird": "40 000", "@no_contributions": "0"},
                {
                    group["label"]: group["income_kzt"]
                    for group in groups
                    if isinstance(group, dict)
                },
            )
            self.assertEqual(1, result.data["unknown_period_rows"])
            base: dict[str, Json] = {
                "start": "2026-11-01",
                "end": "2026-12-01",
                "axis": "target_month",
                "group": "resident",
                "residents": ["@underbird"],
            }
            examples: tuple[tuple[dict[str, Json], str], ...] = (
                ({"purpose": "Донат"}, "3 000"),
                ({"purposes": ["Взнос", "Донат"]}, "43 000"),
                ({"purpose": "Донат", "axis": "paid_on"}, "3 000"),
            )
            for filters, expected in examples:
                args = dict(base)
                args.update(filters)
                followup = (
                    await BudgetAnalytics()
                    .new_turn()
                    .execute(
                        budget,
                        BudgetTurn(201, "followup", True),
                        Call("report_journal", args, "sum"),
                    )
                )
                self.assertEqual(Outcome.OK, followup.outcome)
                summary = followup.data["totals"]
                assert isinstance(summary, dict)
                self.assertEqual(expected, summary["income_kzt"])
                if "purposes" in filters:
                    detail = followup.data["by_resident_purpose"]
                    assert isinstance(detail, list)
                    self.assertEqual(
                        {"Взнос": "40 000", "Донат": "3 000"},
                        {
                            row["purpose"]: row["income_kzt"]
                            for row in detail
                            if isinstance(row, dict)
                        },
                    )

    async def test_month_axes_exact_money_and_access(self) -> None:
        with TemporaryDirectory() as tmp:
            budget, store = _budget(Path(tmp) / "budget.sqlite")
            analytics = BudgetAnalytics()
            resident = BudgetTurn(201, "resident", True)
            paid_args: dict[str, Json] = {
                "start": "2026-11-01",
                "end": "2026-12-01",
                "axis": "paid_on",
            }
            paid = await analytics.new_turn().execute(
                budget, resident, Call("report_journal", paid_args, "paid")
            )
            self.assertEqual(Outcome.OK, paid.outcome)
            self.assertEqual(
                {
                    "income_minor": 9007199256740993,
                    "expense_minor": 4000000,
                    "net_minor": 9007199252740993,
                    "count": 4,
                    "income_kzt": "90 071 992 567 409,93",
                    "expense_kzt": "40 000",
                    "net_kzt": "90 071 992 527 409,93",
                },
                paid.data["totals"],
            )
            self.assertNotIn("Private", json.dumps(paid.data))
            target = await analytics.new_turn().execute(
                budget,
                resident,
                Call("report_journal", {**paid_args, "axis": "target_month"}, "target"),
            )
            self.assertEqual(
                {
                    "income_minor": 4000000,
                    "expense_minor": 4000000,
                    "net_minor": 0,
                    "count": 3,
                    "income_kzt": "40 000",
                    "expense_kzt": "40 000",
                    "net_kzt": "0",
                },
                target.data["totals"],
            )
            self.assertEqual(2, target.data["unknown_period_rows"])
            denied = await analytics.new_turn().execute(
                budget, BudgetTurn(299, "guest"), Call("report_journal", paid_args, "denied")
            )
            self.assertEqual(Outcome.FORBIDDEN, denied.outcome)
            self.assertEqual((), store.snapshot())

    async def test_group_photo_uses_exact_report_and_supports_replies(self) -> None:
        with TemporaryDirectory() as tmp:
            budget, store = _budget(Path(tmp) / "budget.sqlite")
            store.accept_provider_notice(201)
            args: dict[str, Json] = {
                "start": "2026-11-01",
                "end": "2026-12-01",
                "axis": "target_month",
                "group": "month",
                "chart_measure": "income_expense",
            }
            model = ScriptedModel(
                Call("report_journal", args, "chart"),
                Reply("За ноябрь поступило 40 000 ₸, потрачено 40 000 ₸."),
                Reply("Это операции за целевой ноябрь."),
            )
            bot = AsyncMock(spec=Bot)
            bot.username = "TestBot"
            bot.id = 123456
            agent = TelegramBudget(
                budget,
                store,
                BudgetLoop(ScriptedModel(), BUDGET_TOOLS),
                TestReceiptReader(),
                -100123,
                _ROLES.accountant_id,
                group_loop=BudgetLoop(model, (*GROUP_TOOLS, REPORT_TOOL)),
                analytics_enabled=True,
            )
            first = private_update(10, "@TestBot График за ноябрь")
            message = first.message
            message.chat.type = "supergroup"
            message.chat_id = -100123
            message.parse_entities.return_value = {0: "@TestBot"}
            message.effective_attachment = None
            message.reply_photo = AsyncMock()
            message.reply_photo.return_value.message_id = 11
            await agent.handle_group(first, bot)
            message.reply_photo.assert_awaited_once()
            message.reply_text.assert_not_called()
            photo = message.reply_photo.await_args.args[0]
            with Image.open(BytesIO(photo.input_file_content)) as image:
                self.assertEqual("PNG", image.format)
                self.assertEqual((1200, 640), image.size)
            exchange = model.received_exchanges[1][0].result.data
            self.assertEqual("ready", exchange["chart"])
            self.assertEqual(
                [
                    {
                        "label": "2026-11",
                        "income_minor": 4000000,
                        "expense_minor": 4000000,
                        "net_minor": 0,
                        "count": 3,
                        "income_kzt": "40 000",
                        "expense_kzt": "40 000",
                        "net_kzt": "0",
                    }
                ],
                exchange["groups"],
            )
            next_turn = private_update(12, "А за какой период?", reply_to=11)
            next_turn.message.chat.type = "supergroup"
            next_turn.message.chat_id = -100123
            next_turn.message.parse_entities.return_value = {}
            next_turn.message.effective_attachment = None
            next_turn.message.reply_to_message.from_user.id = bot.id
            await agent.handle_group(next_turn, bot)
            self.assertEqual(2, len(model.requests[-1].history))
            self.assertIn("40 000", model.requests[-1].history[-1].text)
            next_turn.message.reply_text.assert_awaited_once()

    async def test_chart_group_budget_is_independent_of_twelve_months(self) -> None:
        months = [
            date(1995 + index // 12, index % 12 + 1, 1) for index in range(MAX_CHART_GROUPS + 2)
        ]
        sheet = json.dumps(
            {
                "values": [
                    *[
                        [month.isoformat(), "Resident", "Приход", 100, 100, "", "Взнос", "Факт", ""]
                        for month in months[:-1]
                    ],
                    ["", "Текущий баланс", "", 0],
                ]
            }
        )
        with TemporaryDirectory() as tmp:
            budget, _ = _budget(Path(tmp) / "budget.sqlite", sheet)
            analytics = BudgetAnalytics()
            resident = BudgetTurn(201, "resident", True)
            args: dict[str, Json] = {
                "start": months[0].isoformat(),
                "axis": "paid_on",
                "group": "month",
                "chart_measure": "income_expense",
            }
            turn = analytics.new_turn()
            for size in (13, 14, MAX_CHART_GROUPS + 1, MAX_CHART_GROUPS):
                with self.subTest(size=size):
                    if size in (13, 14, MAX_CHART_GROUPS + 1):
                        turn = analytics.new_turn()
                    result = await turn.execute(
                        budget,
                        resident,
                        Call("report_journal", {**args, "end": months[size].isoformat()}, "chart"),
                    )
                    self.assertEqual(Outcome.OK, result.outcome)
                    self.assertEqual(size, result.data["group_count"])
                    totals = result.data["totals"]
                    assert isinstance(totals, dict)
                    self.assertEqual(size * 10_000, totals["net_minor"])
                    if size > MAX_CHART_GROUPS:
                        self.assertEqual("too_many_groups", result.data["chart"])
                        self.assertIsNone(turn.photo)
                    else:
                        self.assertEqual("ready", result.data["chart"])
                        assert turn.photo is not None
                        with Image.open(BytesIO(turn.photo)) as image:
                            self.assertEqual("PNG", image.format)

    @unittest.skipUnless(
        os.getenv("HACKERSPACE_RUN_BUDGET_LIVE_EVAL") == "1", "live eval is opt-in"
    )
    async def test_live_model_uses_report_for_chart(self) -> None:
        oauth = CodexOAuth(
            Path(os.environ["HACKERSPACE_CODEX_CREDENTIAL_CACHE"]),
            os.environ["HACKERSPACE_CODEX_ACCOUNT_ID"],
        )
        model = CodexBudget(os.getenv("HACKERSPACE_BUDGET_MODEL") or "gpt-6-luna", oauth.respond)
        with TemporaryDirectory() as tmp:
            budget, store = _budget(Path(tmp) / "budget.sqlite")
            analytics = BudgetAnalytics().new_turn()
            bridge = GroupBudgetBridge(
                budget,
                BudgetTurn(201, "synthetic", True, local_date=date(2026, 12, 3)),
                "https://t.me/SyntheticBot",
                analytics=analytics,
            )
            result = await BudgetLoop(model, (*GROUP_TOOLS, REPORT_TOOL)).run(
                Request(
                    "Построй график расходов Black Ice по статьям по датам операций "
                    "за ноябрь 2026 года и назови общую сумму."
                ),
                bridge,
            )
            self.assertIsNone(result.inability)
            report = next(e.result for e in result.exchanges if e.call.name == "report_journal")
            self.assertEqual(Outcome.OK, report.outcome)
            self.assertEqual("paid_on", report.data["axis"])
            self.assertEqual("expense_article", report.data["group"])
            self.assertEqual("ready", report.data["chart"])
            self.assertRegex(result.reply, r"40\s*000")
            self.assertIsNotNone(analytics.photo)
            self.assertEqual((), store.snapshot())

            unavailable = await BudgetLoop(model, GROUP_TOOLS).run(
                Request("На сколько мы вышли в минус по операциям с датой в ноябре 2026?"),
                GroupBudgetBridge(
                    budget,
                    BudgetTurn(201, "synthetic-disabled", True, local_date=date(2026, 12, 3)),
                    "https://t.me/SyntheticBot",
                ),
            )
            self.assertIsNone(unavailable.inability)
            self.assertEqual((), unavailable.exchanges)
            self.assertNotIn("₸", unavailable.reply)
