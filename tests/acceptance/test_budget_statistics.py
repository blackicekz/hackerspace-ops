import json
import os
import re
import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from hackerspace_agent.adapters.budget_codex import CodexBudget
from hackerspace_agent.adapters.codex_oauth import CodexOAuth
from hackerspace_agent.budget_loop import (
    BudgetLoop,
    BudgetModel,
    Call,
    ChatMessage,
    Json,
    Outcome,
    Reply,
    Request,
)
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS, BudgetBridge
from hackerspace_agent.infrastructure.budget_group import GROUP_TOOLS, GroupBudgetBridge
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetRoles, BudgetTurn, InabilityReason
from hackerspace_backend.application.budget_journal import (
    JournalSnapshot,
    JournalTransaction,
    JournalView,
)

from .test_budget_api import Identifiers
from .test_budget_loop import ScriptedModel

_FIXTURES = Path(__file__).parents[1] / "fixtures/space-budget"
_ROLES = BudgetRoles(202, 203, 204)


def _fixture(name: str) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((_FIXTURES / f"{name}.json").read_text()))


def _budget(path: Path, setup: dict[str, Any]) -> tuple[Budget, SqliteBudgetStore]:
    store = SqliteBudgetStore(path)
    rows = tuple(
        JournalTransaction(datetime.strptime(row[0], "%d.%m.%Y").date(), tuple(row))
        for row in setup.get("journal_rows", ())
    )
    labels = {
        date.fromisoformat(month): label for month, label in setup.get("period_labels", {}).items()
    }
    journal = JournalView(
        lambda: JournalSnapshot(0, rows), store.journal_revision, period_labels=lambda: labels
    )
    return Budget(store, Identifiers(), store, _ROLES, frozenset({"space"}), journal=journal), store


class BudgetStatisticsTranscriptTest(unittest.IsolatedAsyncioTestCase):
    async def _replay(self, fixture: dict[str, Any], model: BudgetModel) -> None:
        setup, oracle = fixture["setup"], fixture["evaluator_only"]
        today = date.fromisoformat(setup["today"])

        async def member_count() -> int:
            return int(setup["telegram_chat_member_count"])

        with TemporaryDirectory() as tmp:
            budget, store = _budget(Path(tmp) / "budget.sqlite", setup)
            loop = BudgetLoop(model, BUDGET_TOOLS)
            history: list[ChatMessage] = []
            for index, step in enumerate(fixture["steps"]):
                text = step["input"]["text"]
                turn = BudgetTurn(_ROLES.administrator_id, f"synthetic:{index}", local_date=today)
                result = await loop.run(
                    Request(text, history=tuple(history)),
                    BudgetBridge(
                        budget,
                        turn,
                        member_count=member_count,
                        last_contribution_month=store.last_reply_contribution_month(
                            _ROLES.administrator_id, before=2 * index + 1
                        ),
                    ),
                )
                self.assertIsNone(result.inability)
                matches = [e for e in result.exchanges if e.call.name == oracle["tool"]]
                self.assertTrue(
                    matches,
                    f"Turn {index}: missing stats tool call; synthetic reply={result.reply}",
                )
                data = matches[-1].result.data
                self.assertEqual(Outcome.OK, matches[-1].result.outcome)
                self.assertEqual(oracle["expected_count"], data["count"])
                if "month" in oracle:
                    self.assertEqual(oracle["month"], data["month"])
                if index == 0:
                    self.assertRegex(result.reply, rf"\b{oracle['expected_count']}\b")
                    if "month" in oracle:
                        self.assertRegex(result.reply.casefold(), re.compile(r"ноябр\w*\s+2026"))
                else:
                    self.assertEqual(oracle["expected_names"], data["names"])
                    self.assertIn("include_names", matches[-1].call.arguments)
                    for name in oracle["expected_names"]:
                        self.assertIn(name, result.reply.casefold())
                history.extend((ChatMessage("user", text), ChatMessage("assistant", result.reply)))
                month = data.get("month")
                store.record_chat_message(
                    _ROLES.administrator_id,
                    2 * index + 2,
                    "assistant",
                    result.reply,
                    contribution_month=month if isinstance(month, str) else None,
                )
            self.assertEqual((), store.snapshot())

    async def test_current_resident_count_transcript(self) -> None:
        await self._replay(
            _fixture("resident-count"),
            ScriptedModel(
                Call("read_resident_count", {}, "count"),
                Reply("В чате сейчас 9 участников без этого бота."),
            ),
        )

    async def test_monthly_count_and_name_followup_transcript(self) -> None:
        await self._replay(
            _fixture("monthly-contribution-summary"),
            ScriptedModel(
                Call("read_monthly_contributions", {"month": "2026-11"}, "count"),
                Reply("За ноябрь 2026 года взносы есть у 2 имён по журналу."),
                Call(
                    "read_monthly_contributions",
                    {"month": "2026-11", "include_names": True},
                    "names",
                ),
                Reply("@resident_one и @resident_two."),
            ),
        )

    async def test_group_balance_rejects_undeclared_arguments_before_reading_journal(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            reads: list[str] = []

            def read() -> JournalSnapshot:
                reads.append("read")
                return JournalSnapshot(17_200, ())

            budget = Budget(
                store,
                Identifiers(),
                store,
                _ROLES,
                frozenset({"space"}),
                journal=JournalView(read, store.journal_revision),
            )
            bridge = GroupBudgetBridge(
                budget, BudgetTurn(201, "balance", True), "https://t.me/test"
            )
            invalid = BudgetLoop(
                ScriptedModel(
                    Call("read_balance", {"ignored": True}, "invalid"), Reply("Уточните.")
                ),
                GROUP_TOOLS,
            )
            result = await invalid.run(Request("Какой баланс?"), bridge)
            self.assertEqual(Outcome.CLARIFY, result.exchanges[0].result.outcome)
            self.assertEqual(
                {"reason": "undeclared_argument", "field": "ignored"},
                result.exchanges[0].result.data,
            )
            self.assertEqual([], reads)
            self.assertEqual((), store.notifications())
            valid = BudgetLoop(
                ScriptedModel(Call("read_balance", {}, "valid"), Reply("Баланс прочитан.")),
                GROUP_TOOLS,
            )
            result = await valid.run(Request("Какой баланс?"), bridge)
            self.assertEqual(Outcome.OK, result.exchanges[0].result.outcome)
            self.assertEqual(17_200, result.exchanges[0].result.data["balance_kzt"])
            self.assertEqual(["read"], reads)

    async def test_journal_count_must_conform_to_schema_when_present(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            reads: list[str] = []

            def read() -> JournalSnapshot:
                reads.append("read")
                return JournalSnapshot(17_200, ())

            budget = Budget(
                store,
                Identifiers(),
                store,
                _ROLES,
                frozenset({"space"}),
                journal=JournalView(read, store.journal_revision),
            )
            bridge = GroupBudgetBridge(
                budget, BudgetTurn(201, "journal", True), "https://t.me/test"
            )
            for count in (None, True, "4", 1.5, 0, 201):
                with self.subTest(count=count):
                    loop = BudgetLoop(
                        ScriptedModel(
                            Call("read_journal", {"count": count}, "invalid-count"),
                            Reply("Уточните."),
                        ),
                        GROUP_TOOLS,
                    )
                    result = await loop.run(Request("Что в журнале?"), bridge)
                    rejected = result.exchanges[0].result
                    self.assertEqual(Outcome.CLARIFY, rejected.outcome)
                    self.assertEqual(
                        {"reason": "invalid_argument", "field": "count"}, rejected.data
                    )
                    self.assertEqual([], reads)
            valid_arguments: tuple[dict[str, Json], ...] = ({}, {"count": 1}, {"count": 200})
            for arguments in valid_arguments:
                loop = BudgetLoop(
                    ScriptedModel(
                        Call("read_journal", arguments, "valid-count"),
                        Reply("Журнал прочитан."),
                    ),
                    GROUP_TOOLS,
                )
                result = await loop.run(Request("Что в журнале?"), bridge)
                self.assertEqual(Outcome.OK, result.exchanges[0].result.outcome)
                self.assertEqual(17_200, result.exchanges[0].result.data["balance_kzt"])
            self.assertTrue(reads)

    async def test_journal_month_reports_full_match_count_and_rolling_window_has_no_row_cap(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:

            def row(day: str) -> list[str | int]:
                return [
                    day,
                    "Synthetic resident",
                    "Приход",
                    1000,
                    1000,
                    "month",
                    "Взнос",
                    "Факт",
                    "",
                ]

            budget, _ = _budget(
                Path(directory) / "budget.sqlite",
                {
                    "journal_rows": [
                        row("31.12.2026"),
                        row("30.12.2026"),
                        *[row("15.12.2026") for _ in range(204)],
                        row("01.12.2026"),
                        row("30.11.2026"),
                    ]
                },
            )
            bridge = GroupBudgetBridge(
                budget,
                BudgetTurn(201, "journal-windows", True, local_date=date(2026, 12, 30)),
                "https://t.me/test",
            )
            examples: tuple[tuple[dict[str, Json], int, int | None], ...] = (
                ({}, 20, None),
                ({"month": "2026-12"}, 200, 207),
                ({"month": "2026-12", "count": 2, "last_30_days": False}, 2, 207),
                ({"last_30_days": True}, 206, None),
            )
            for args, expected_rows, expected_matches in examples:
                result = await bridge.execute(Call("read_journal", args, "journal"))
                self.assertEqual(Outcome.OK, result.outcome)
                self.assertEqual(expected_matches, result.data["matching_count"])
                rows = result.data["transactions"]
                assert isinstance(rows, list)
                self.assertEqual(expected_rows, len(rows))
                if args.get("last_30_days") is True:
                    self.assertEqual(
                        {"2026-12-01", "2026-12-15", "2026-12-30"},
                        {row["date"] for row in rows if isinstance(row, dict)},
                    )
            invalid_filters: tuple[dict[str, Json], ...] = ({"month": "2026-12"}, {"count": 1})
            for filters in invalid_filters:
                invalid = await bridge.execute(
                    Call("read_journal", {**filters, "last_30_days": True}, "invalid")
                )
                self.assertEqual(Outcome.CLARIFY, invalid.outcome)

    async def test_monthly_contributions_needs_names_even_for_count_only(self) -> None:
        def row(name: str, period: str = "december") -> list[str | int]:
            return ["01.12.2026", name, "Приход", 1000, 1000, period, "Взнос", "Факт", ""]

        with TemporaryDirectory() as directory:
            for anonymous in (False, True):
                setup = {
                    "period_labels": {"2026-12-01": "december", "2026-11-01": "november"},
                    "journal_rows": [
                        row("Synthetic Resident"),
                        row(" synthetic  resident "),
                        row("анонимно", "november"),
                    ]
                    + ([row("Аноним")] if anonymous else []),
                }
                budget, _ = _budget(Path(directory) / f"{anonymous}.sqlite", setup)
                bridge = GroupBudgetBridge(
                    budget, BudgetTurn(201, "monthly", True), "https://t.me/test"
                )
                for include_names in (False, True):
                    with self.subTest(anonymous=anonymous, include_names=include_names):
                        result = await bridge.execute(
                            Call(
                                "read_monthly_contributions",
                                {
                                    "month": "2026-12",
                                    "include_names": include_names,
                                },
                                "monthly",
                            )
                        )
                        if anonymous:
                            self.assertEqual(Outcome.CLARIFY, result.outcome)
                            self.assertNotIn("count", result.data)
                            self.assertNotIn("names", result.data)
                        else:
                            self.assertEqual(Outcome.OK, result.outcome)
                            self.assertEqual(1, result.data["count"])
                            self.assertIs(include_names, result.data["names_available"])
                            self.assertEqual(
                                ["Synthetic Resident"] if include_names else None,
                                result.data["names"],
                            )

    async def test_group_balance_distinguishes_denial_from_a_read_failure(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            tape: list[str] = []

            def read() -> JournalSnapshot:
                tape.append("read")
                raise OSError("journal unavailable")

            budget = Budget(
                store,
                Identifiers(),
                store,
                _ROLES,
                frozenset({"space"}),
                journal=JournalView(read, store.journal_revision),
            )
            call = Call("read_balance", {}, "balance")
            guest = GroupBudgetBridge(budget, BudgetTurn(201, "guest"), "https://t.me/test")
            self.assertEqual(Outcome.FORBIDDEN, (await guest.execute(call)).outcome)
            self.assertEqual(Outcome.FORBIDDEN, (await guest.execute(call)).outcome)
            self.assertEqual([], tape)
            (notice,) = store.notifications()
            self.assertEqual(
                ("guest", _ROLES.administrator_id, InabilityReason.FORBIDDEN),
                (notice.source_ref, notice.destination, notice.reason),
            )
            member = GroupBudgetBridge(budget, BudgetTurn(201, "member", True), "https://t.me/test")
            self.assertEqual(Outcome.FAILED, (await member.execute(call)).outcome)
            self.assertEqual(["read"], tape)

    async def test_residents_can_read_names_and_monthly_transactions_from_group(self) -> None:
        fixture = _fixture("monthly-contribution-summary")
        call = Call(
            "read_monthly_contributions", {"month": "2026-11", "include_names": True}, "list"
        )
        with TemporaryDirectory() as tmp:
            budget, _ = _budget(Path(tmp) / "budget.sqlite", fixture["setup"])
            resident = BudgetBridge(budget, BudgetTurn(201, "resident", True))
            group = GroupBudgetBridge(budget, BudgetTurn(201, "group", True), "https://t.me/test")
            for bridge in (resident, group):
                result = await bridge.execute(call)
                self.assertEqual(Outcome.OK, result.outcome)
                self.assertEqual(2, result.data["count"])
                self.assertEqual(fixture["evaluator_only"]["expected_names"], result.data["names"])
            outsider = BudgetBridge(budget, BudgetTurn(999, "nonresident"))
            self.assertEqual(Outcome.FORBIDDEN, (await outsider.execute(call)).outcome)

            december = await group.execute(Call("read_journal", {"month": "2026-12"}, "journal"))
            self.assertEqual(Outcome.OK, december.outcome)
            self.assertEqual(2, december.data["matching_count"])
            rows = december.data["transactions"]
            assert isinstance(rows, list)
            self.assertEqual(
                {"2026-12-01", "2026-12-02"},
                {row["date"] for row in rows if isinstance(row, dict)},
            )
            limited = await group.execute(
                Call("read_journal", {"month": "2026-12", "count": 1}, "limited")
            )
            self.assertEqual(2, limited.data["matching_count"])
            self.assertEqual(rows[:1], limited.data["transactions"])
            self.assertEqual(
                Outcome.UNSUPPORTED,
                (await group.execute(Call("record_claim", {}, "write"))).outcome,
            )

    @unittest.skipUnless(
        os.getenv("HACKERSPACE_RUN_BUDGET_LIVE_EVAL") == "1", "live eval is opt-in"
    )
    async def test_live_model_understands_both_reference_questions(self) -> None:
        oauth = CodexOAuth(
            Path(os.environ["HACKERSPACE_CODEX_CREDENTIAL_CACHE"]),
            os.environ["HACKERSPACE_CODEX_ACCOUNT_ID"],
        )
        model = CodexBudget(os.getenv("HACKERSPACE_BUDGET_MODEL") or "gpt-6-luna", oauth.respond)
        for name in ("resident-count", "monthly-contribution-summary"):
            with self.subTest(name=name):
                await self._replay(_fixture(name), model)
