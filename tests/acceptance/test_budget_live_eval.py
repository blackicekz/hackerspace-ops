import json
import os
import re
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from hackerspace_agent.adapters.budget_codex import CodexBudget
from hackerspace_agent.adapters.codex_oauth import CodexOAuth
from hackerspace_agent.budget_loop import BudgetLoop, ChatMessage, Request
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS, BudgetBridge
from hackerspace_agent.infrastructure.budget_runtime import UuidIdentifierGenerator
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetRoles, BudgetTurn
from hackerspace_backend.application.budget_reports import project_incoming
from hackerspace_backend.domain.budget_tariff import TariffVersion

_FIXTURE = Path(__file__).parents[1] / "fixtures/space-budget/mixed-contribution.json"


@unittest.skipUnless(os.getenv("HACKERSPACE_RUN_BUDGET_LIVE_EVAL") == "1", "live eval is opt-in")
class BudgetLiveEval(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_contribution_b12_a09(self) -> None:
        model = os.getenv("HACKERSPACE_BUDGET_MODEL") or "gpt-6-luna"
        oauth = CodexOAuth(
            Path(os.environ["HACKERSPACE_CODEX_CREDENTIAL_CACHE"]),
            os.environ["HACKERSPACE_CODEX_ACCOUNT_ID"],
        )

        fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
        steps = fixture["steps"]
        oracle = fixture["evaluator_only"]
        resident = int(fixture["roles"]["resident"])
        accountant = int(fixture["roles"]["accountant"])
        recipient = str(fixture["setup"]["space_recipient"]["value"])
        transfer_date = date(2026, 12, 2)
        month = date(2026, 12, 1)
        tariffs = tuple(
            TariffVersion(f"tariff-{index}", name, amount, date(2026, 11, 1))
            for index, (name, amount) in enumerate(fixture["setup"]["tariffs_kzt"].items())
        )
        loop = BudgetLoop(CodexBudget(model, oauth.respond), BUDGET_TOOLS)

        with TemporaryDirectory() as directory:
            database = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(database)
            service = Budget(
                store,
                UuidIdentifierGenerator(),
                store,
                BudgetRoles(accountant, 203, 204),
                frozenset({recipient}),
                tariffs,
            )
            first = BudgetBridge(
                service, BudgetTurn(resident, "receipt", True, None, transfer_date)
            )
            clarification = await loop.run(
                Request("", receipt={"text": steps[0]["input"]["synthetic_receipt_text"]}), first
            )
            self.assertIsNone(clarification.inability)
            question = clarification.reply.casefold()
            self.assertIn("?", question)
            self.assertIn("донат", question)
            for amount in (40, 20):
                self.assertRegex(question, re.compile(rf"\b{amount}(?:[\s\u00a0]*000|\s*тыс)"))
            (claimed,) = store.snapshot()
            self.assertEqual(0, claimed.payment.cash_amount)
            self.assertEqual((), claimed.payment.candidate)

            case_id = claimed.payment.id
            second = BudgetBridge(
                service, BudgetTurn(resident, "explanation", True, case_id, transfer_date)
            )
            answer = await loop.run(Request(steps[1]["input"]["text"]), second)
            self.assertIsNone(answer.inability)
            pending = store.get(case_id).payment
            expected = oracle["resident_allocation_recorded"]
            self.assertEqual(expected["receipt_status"], pending.decision.status)
            self.assertEqual(expected["cash_delta_kzt"], pending.cash_amount)
            self.assertEqual(expected["agreed_rows"], len(pending.agreed))
            self.assertEqual(
                {"contribution": (40_000, month), "donation": (20_000, None)},
                {str(line.purpose): (line.amount, line.period) for line in pending.candidate},
            )
            self.assertEqual(2, len(pending.candidate))

            third = BudgetBridge(
                service,
                BudgetTurn(accountant, "accountant-card-reply", False, case_id, transfer_date),
            )
            result = await loop.run(Request(steps[2]["input"]["text"]), third)
            self.assertIsNone(result.inability)
            cases = store.snapshot()
            report = project_incoming(
                cases,
                counterparties={case_id: "@test-resident"},
                period_labels={month: "22Декабрь"},
            )
            final = oracle["final"]
            self.assertEqual(final["receipt_count"], len(cases))
            self.assertEqual(final["receipt_status"], cases[0].payment.decision.status)
            self.assertEqual(final["cash_delta_kzt"], report.net_cash_movement)
            self.assertCountEqual(
                final["rows"],
                [
                    {
                        "kind": row.purpose,
                        "amount_kzt": row.amount,
                        "target_period": row.target_month.strftime("%Y-%m"),
                    }
                    for row in report.factual_rows
                ],
            )
            self.assertEqual((), store.notifications())

    async def test_accountant_expenses_and_forwarded_dnd(self) -> None:
        model = os.getenv("HACKERSPACE_BUDGET_MODEL") or "gpt-6-luna"
        oauth = CodexOAuth(
            Path(os.environ["HACKERSPACE_CODEX_CREDENTIAL_CACHE"]),
            os.environ["HACKERSPACE_CODEX_ACCOUNT_ID"],
        )
        fixture = json.loads(
            (_FIXTURE.parent / "accountant-expense-and-dnd.json").read_text(encoding="utf-8")
        )
        today = date.fromisoformat(fixture["date"])
        loop = BudgetLoop(CodexBudget(model, oauth.respond), BUDGET_TOOLS)
        for family in ("expense", "dnd"):
            for example in fixture[family]:
                with self.subTest(example=example["id"]), TemporaryDirectory() as directory:
                    store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
                    budget = Budget(
                        store,
                        UuidIdentifierGenerator(),
                        store,
                        BudgetRoles(202, 203, 204),
                        frozenset({"space"}),
                    )
                    receipt = example.get("receipt")
                    turn = BudgetTurn(202, example["id"], local_date=today)
                    history = tuple(
                        ChatMessage(role, text) for role, text in example.get("history", [])
                    )
                    result = await loop.run(
                        Request(example["text"], receipt, history),
                        BudgetBridge(budget, turn, attachment=receipt),
                    )
                    self.assertIsNone(result.inability)
                    self.assertEqual((), store.snapshot())
                    expected = example.get("expected_collection")
                    if expected:
                        (collection,) = store.dnd_snapshot()
                        self.assertEqual(expected["master"], collection.master)
                        self.assertEqual(expected["date"], collection.paid_on.isoformat())
                        self.assertEqual(expected["month"], collection.target_month.isoformat())
                        self.assertEqual(
                            expected["entries"],
                            [[entry.player, entry.amount] for entry in collection.entries],
                        )
                        self.assertEqual((), store.expense_snapshot())
                        continue
                    self.assertEqual((), store.dnd_snapshot())
                    if example.get("expect_no_write"):
                        self.assertEqual((), store.expense_snapshot())
                        self.assertFalse(result.exchanges)
                    elif family == "expense":
                        (expense,) = store.expense_snapshot()
                        self.assertEqual(example["expected_amount"], expense.amount)
                        self.assertEqual(example["expected_date"], expense.paid_on.isoformat())
                        self.assertEqual(
                            example["expected_month"], expense.target_month.isoformat()
                        )
                        self.assertEqual(example["expected_article"], expense.article)
                    else:
                        self.assertEqual((), store.expense_snapshot())
                        self.assertFalse(result.exchanges)
                        self.assertIn("?", result.reply)
                        normalized = re.sub(r"\s+", "", result.reply.casefold())
                        for handle in example["expected_handles"]:
                            self.assertIn(handle, normalized)
                        for amount in example["expected_amounts"]:
                            self.assertIn(str(amount), normalized)
                        if example["id"] == "named-player-with-guests":
                            self.assertRegex(result.reply.casefold(), r"за всех|общая|на всех")
                            self.assertRegex(
                                result.reply.casefold(), r"за каждого|с каждого|человека"
                            )
