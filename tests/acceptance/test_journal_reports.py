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
from hackerspace_agent.budget_loop import (
    BudgetLoop,
    Call,
    Json,
    Outcome,
    Reply,
    Request,
    ToolResult,
)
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
from hackerspace_backend.application.budget import Budget, BudgetRoles, BudgetTurn
from hackerspace_backend.application.budget_journal import JournalSnapshot, JournalView
from PIL import Image
from telegram import Bot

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

    async def test_resident_breakdown_is_sparse_and_unknown_target_periods_are_counted_only(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            sheet = json.dumps(
                {
                    "values": [
                        [
                            "28.11.2026",
                            "@test_resident",
                            "Приход",
                            1000,
                            1000,
                            "21Ноябрь",
                            "Взнос",
                            "Факт",
                            "",
                        ],
                        [
                            "28.11.2026",
                            "@test_resident",
                            "Приход",
                            500,
                            500,
                            "unmapped",
                            "Донат",
                            "Факт",
                            "",
                        ],
                        [
                            "28.11.2026",
                            "@test_resident",
                            "Приход",
                            150,
                            150,
                            "unmapped",
                            "D&D",
                            "Факт",
                            "",
                        ],
                        [
                            "28.11.2026",
                            "@unrequested",
                            "Приход",
                            100,
                            100,
                            "unmapped",
                            "Донат",
                            "Факт",
                            "",
                        ],
                        ["", "Текущий баланс", "", 1750],
                    ]
                }
            )
            budget, _ = _budget(Path(tmp) / "budget.sqlite", sheet)
            for axis, unknown, matches in (
                ("target_month", 1, {"Взнос": 100_000}),
                ("paid_on", 0, {"Взнос": 100_000, "Донат": 50_000}),
            ):
                with self.subTest(axis=axis):
                    call = Call(
                        "report_journal",
                        {
                            "start": "2026-11-01",
                            "end": "2026-12-01",
                            "axis": axis,
                            "group": "resident",
                            "residents": ["@test_resident", "@no_matches"],
                            "purposes": ["Взнос", "Донат"],
                        },
                        "report",
                    )
                    result = (
                        await BudgetAnalytics()
                        .new_turn()
                        .execute(
                            budget,
                            BudgetTurn(201, "resident-breakdown", True),
                            call,
                        )
                    )
                    self.assertEqual(Outcome.OK, result.outcome)
                    self.assertEqual(unknown, result.data["unknown_period_rows"])
                    self.assertNotIn("rows", result.data)
                    totals, groups, pairs = (
                        result.data[key] for key in ("totals", "groups", "by_resident_purpose")
                    )
                    assert (
                        isinstance(totals, dict)
                        and isinstance(groups, list)
                        and isinstance(pairs, list)
                    )
                    self.assertEqual(len(matches), totals["count"])
                    self.assertEqual(sum(matches.values()), totals["income_minor"])
                    self.assertEqual(
                        {"@no_matches": 0, "@test_resident": sum(matches.values())},
                        {
                            row["label"]: row["income_minor"]
                            for row in groups
                            if isinstance(row, dict)
                        },
                    )
                    self.assertEqual(
                        {
                            ("@test_resident", purpose): amount
                            for purpose, amount in matches.items()
                        },
                        {
                            (row["label"], row["purpose"]): row["income_minor"]
                            for row in pairs
                            if isinstance(row, dict)
                        },
                    )

    async def test_resident_report_defaults_to_contributions_not_donations(self) -> None:
        with TemporaryDirectory() as tmp:
            sheet = json.dumps(
                {
                    "values": [
                        [
                            "01.12.2026",
                            "@test_resident",
                            "Приход",
                            1000,
                            1000,
                            "",
                            "Взнос",
                            "Факт",
                            "",
                        ],
                        [
                            "01.12.2026",
                            "@test_resident",
                            "Приход",
                            500,
                            500,
                            "",
                            "Донат",
                            "Факт",
                            "",
                        ],
                        ["", "Текущий баланс", "", 1500],
                    ]
                }
            )
            budget, _ = _budget(Path(tmp) / "budget.sqlite", sheet)
            common: dict[str, Json] = {
                "start": "2026-12-01",
                "end": "2027-01-01",
                "axis": "paid_on",
            }
            named: dict[str, Json] = {"group": "resident", "residents": ["@test_resident"]}
            examples: tuple[tuple[dict[str, Json], int, list[str]], ...] = (
                ({}, 150_000, []),
                (named, 100_000, ["Взнос"]),
                ({"group": "resident", "top": 3}, 100_000, ["Взнос"]),
                ({**named, "purposes": ["Взнос", "Донат"]}, 150_000, ["Взнос", "Донат"]),
            )
            for filters, income, purposes in examples:
                with self.subTest(filters=filters):
                    result = (
                        await BudgetAnalytics()
                        .new_turn()
                        .execute(
                            budget,
                            BudgetTurn(201, "resident-default", True),
                            Call("report_journal", {**common, **filters}, "report"),
                        )
                    )
                    self.assertEqual(Outcome.OK, result.outcome)
                    totals = result.data["totals"]
                    assert isinstance(totals, dict)
                    self.assertEqual(income, totals["income_minor"])
                    self.assertEqual(purposes, result.data["purposes"])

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

    async def test_group_report_rejects_empty_purpose_before_reading_journal(self) -> None:
        with TemporaryDirectory() as tmp:
            budget, store = _budget(Path(tmp) / "budget.sqlite")
            resident = BudgetTurn(201, "group-report", True)
            base: dict[str, Json] = {"start": "2026-11-01", "end": "2026-12-01", "axis": "paid_on"}

            async def run(filters: dict[str, Json]) -> ToolResult:
                model = ScriptedModel(
                    Call("report_journal", {**base, **filters}, "report"), Reply("Отчёт.")
                )
                bridge = GroupBudgetBridge(
                    budget,
                    resident,
                    "https://t.me/test",
                    analytics=BudgetAnalytics().new_turn(),
                )
                turn = await BudgetLoop(model, (*GROUP_TOOLS, REPORT_TOOL)).run(
                    Request("Отчёт"), bridge
                )
                return turn.exchanges[0].result

            with patch.object(budget, "journal_report", wraps=budget.journal_report) as read:
                invalid_filters: tuple[dict[str, Json], ...] = (
                    {"purpose": ""},
                    {
                        "purpose": "",
                        "purposes": ["Донат"],
                        "group": "resident",
                        "residents": ["@test"],
                    },
                )
                for filters in invalid_filters:
                    result = await run(filters)
                    self.assertEqual(Outcome.CLARIFY, result.outcome)
                    self.assertEqual(
                        {"reason": "invalid_argument", "field": "purpose"}, result.data
                    )
                read.assert_not_called()
                result = await run({})
                self.assertEqual(Outcome.OK, result.outcome)
                total = result.data["totals"]
                assert isinstance(total, dict)
                self.assertEqual(4, total["count"])
                read.assert_called_once()
                filtered = await run({"purpose": "Донат"})
                self.assertEqual(Outcome.OK, filtered.outcome)
                subtotal = filtered.data["totals"]
                assert isinstance(subtotal, dict)
                self.assertEqual(1, subtotal["count"])
            self.assertEqual((), store.snapshot())

    async def test_monthly_count_excludes_exact_zero_after_fractional_reversal(self) -> None:
        sheet = """{"values":[
          ["28.11.2026","@net_zero","Приход",1000.10,1000.10,"21Ноябрь","Взнос","Факт",""],
          ["28.11.2026","@net_zero","Приход",1000.20,1000.20,"21Ноябрь","Взнос","Факт",""],
          ["30.11.2026","@net_zero","Приход",-2000.30,-2000.30,"21Ноябрь","Взнос","Факт",""],
          ["30.11.2026","@positive","Приход",0.01,0.01,"21Ноябрь","Взнос","Факт",""],
          ["","Текущий баланс","",0.01]
        ]}"""
        with TemporaryDirectory() as tmp:
            budget, store = _budget(Path(tmp) / "budget.sqlite", sheet)
            member = BudgetTurn(201, "monthly-net", True)
            for include_names in (False, True):
                with self.subTest(include_names=include_names):
                    call = Call(
                        "read_monthly_contributions",
                        {
                            "month": "2026-11",
                            "include_names": include_names,
                        },
                        "count",
                    )
                    model = ScriptedModel(call, Reply("Итог."))
                    bridge = GroupBudgetBridge(budget, member, "https://t.me/test")
                    turn = await BudgetLoop(model, GROUP_TOOLS).run(
                        Request("Сколько взносов?"), bridge
                    )
                    result = turn.exchanges[0].result
                    self.assertEqual(Outcome.OK, result.outcome)
                    self.assertEqual(1, result.data["count"])
                    self.assertEqual(["@positive"] if include_names else None, result.data["names"])
                    self.assertIs(include_names, result.data["names_available"])
            self.assertEqual((), store.snapshot())

    async def test_failed_chart_still_completes_report_with_totals_only(self) -> None:
        with TemporaryDirectory() as tmp:
            budget, store = _budget(Path(tmp) / "budget.sqlite")
            analytics = BudgetAnalytics().new_turn()
            resident = BudgetTurn(201, "resident", True)
            call = Call(
                "report_journal",
                {
                    "start": "2026-11-01",
                    "end": "2026-12-01",
                    "axis": "paid_on",
                    "chart_measure": "income_expense",
                },
                "chart",
            )
            with patch(
                "hackerspace_agent.infrastructure.budget_analytics.render_chart",
                side_effect=OSError("synthetic rendering failure"),
            ) as render:
                result = await analytics.execute(budget, resident, call)
                self.assertEqual(Outcome.OK, result.outcome)
                self.assertEqual("unavailable", result.data["chart"])
                self.assertIn("totals", result.data)
                self.assertIsNone(analytics.photo)
                retry = await analytics.execute(budget, resident, call)
                self.assertEqual(Outcome.CLARIFY, retry.outcome)
                self.assertEqual("use_the_completed_report", retry.data["reason"])
                empty_date = await analytics.execute(
                    budget,
                    resident,
                    Call("report_journal", {**call.arguments, "end": ""}, "empty-date"),
                )
                self.assertEqual(Outcome.CLARIFY, empty_date.outcome)
                self.assertEqual({"reason": "invalid_argument", "field": "end"}, empty_date.data)
                malformed = await analytics.execute(
                    budget,
                    resident,
                    Call("report_journal", {**call.arguments, "start": None}, "invalid"),
                )
                self.assertEqual(Outcome.CLARIFY, malformed.outcome)
                self.assertEqual({"reason": "invalid_argument", "field": "start"}, malformed.data)
                reversed_range = await analytics.execute(
                    budget,
                    resident,
                    Call(
                        "report_journal", {**call.arguments, "end": "2026-10-01"}, "reversed-range"
                    ),
                )
                self.assertEqual(Outcome.CLARIFY, reversed_range.outcome)
                self.assertIn("start must precede", str(reversed_range.data["reason"]))
                render.assert_called_once()
            self.assertEqual((), store.snapshot())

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
