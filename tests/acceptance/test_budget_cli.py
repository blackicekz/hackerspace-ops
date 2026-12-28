import sys
import unittest
from contextlib import redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from hackerspace_agent.budget_loop import BudgetLoop, Call, Json, Outcome, Reply
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS
from hackerspace_agent.infrastructure.budget_cli import _actor, main, run_turn
from hackerspace_agent.infrastructure.budget_runtime import UuidIdentifierGenerator
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetRoles, BudgetTurn
from hackerspace_backend.domain.budget_payment import AllocationLine, Purpose

from .test_budget_loop import ScriptedModel


class FixtureReceipt:
    async def extract(self, content: bytes, media_type: str) -> dict[str, Json]:
        assert content == b"%PDF-synthetic"
        assert media_type == "application/pdf"
        return {
            "amount": "25000",
            "date": "2026-12-02",
            "currency": "KZT",
            "recipient": "space-test",
            "transaction_ref": "test-ref",
        }


class BudgetCliTest(unittest.IsolatedAsyncioTestCase):
    def test_cli_does_not_offer_telegram_only_reads_to_the_model(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(path)
            service = Budget(
                store, UuidIdentifierGenerator(), store, BudgetRoles(202, 203, 204), frozenset()
            )
            provider = AsyncMock()
            provider.next_action.return_value = Reply("Ответ из локального CLI.")
            with (
                patch.object(
                    sys,
                    "argv",
                    [
                        "hackerspace-budget",
                        "--db",
                        str(path),
                        "--role",
                        "resident",
                        "Что доступно?",
                    ],
                ),
                patch("hackerspace_agent.infrastructure.budget_cli.load_budget_config"),
                patch(
                    "hackerspace_agent.infrastructure.budget_cli.build_budget_components",
                    return_value=(service, store, provider),
                ),
                redirect_stdout(StringIO()),
            ):
                main()
            provider.next_action.assert_awaited_once()
            names = {tool.name for tool in provider.next_action.await_args.args[2]}
            self.assertIn("read_journal", names)
            self.assertNotIn("read_resident_count", names)
            self.assertNotIn("report_journal", names)

    async def test_switch_roles_with_persisted_case_between_turns(self) -> None:
        roles = BudgetRoles(502, 503, 504)
        resident, is_resident = _actor("resident", 601, roles)
        accountant, _ = _actor("accountant", 502, roles)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = root / "receipt.pdf"
            receipt.write_bytes(b"%PDF-synthetic")

            def service() -> Budget:
                store = SqliteBudgetStore(root / "test.sqlite")
                return Budget(
                    store, UuidIdentifierGenerator(), store, roles, frozenset({"space-test"})
                )

            plan = await run_turn(
                service(),
                BudgetLoop(
                    ScriptedModel(Call("record_claim", {}, "one"), Reply("Принято")), BUDGET_TOOLS
                ),
                FixtureReceipt(),
                BudgetTurn(resident, "receipt", is_resident),
                "",
                receipt,
            )
            case = plan["case"]
            assert isinstance(case, str)
            rejected = await run_turn(
                service(),
                BudgetLoop(
                    ScriptedModel(
                        Call(
                            "confirm_receipt",
                            {"amount": 25_000, "received_on": "2026-12-02"},
                            "two",
                        )
                    ),
                    BUDGET_TOOLS,
                ),
                FixtureReceipt(),
                BudgetTurn(resident, "unauthorized", is_resident, case),
                "Подтверди",
                None,
            )
            # Valid tool data reaches backend authorization.
            if rejected["inability"] != Outcome.FORBIDDEN:
                self.fail(f"expected backend refusal, got {rejected}")
            decision = date(2026, 12, 2).isoformat()
            final = await run_turn(
                service(),
                BudgetLoop(
                    ScriptedModel(
                        Call(
                            "confirm_receipt", {"amount": 25_000, "received_on": decision}, "three"
                        ),
                        Reply("Получено"),
                    ),
                    BUDGET_TOOLS,
                ),
                FixtureReceipt(),
                BudgetTurn(accountant, "confirm", payment_id=case),
                "Деньги поступили",
                None,
            )
            self.assertEqual(case, final["case"])
            payment = final["payment"]
            assert isinstance(payment, dict)
            self.assertEqual(25_000, payment["cash_kzt"])

    async def test_cash_statement_uses_local_date_and_waits_for_accountant(self) -> None:
        roles = BudgetRoles(502, 503, 504)
        today = date(2026, 12, 3)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.sqlite"
            store = SqliteBudgetStore(path)
            service = Budget(store, UuidIdentifierGenerator(), store, roles, frozenset())
            claim = await run_turn(
                service,
                BudgetLoop(
                    ScriptedModel(
                        Call("record_cash_claim", {"amount": 40_000}, "cash"),
                        Reply("За какой месяц и с каким назначением записать?"),
                    ),
                    BUDGET_TOOLS,
                ),
                FixtureReceipt(),
                BudgetTurn(601, "cash-statement", True, local_date=today),
                "Отдал Николаю 40к наличкой",
                None,
            )
            case_id = claim["case"]
            assert isinstance(case_id, str)
            original = SqliteBudgetStore(path).get(case_id)
            self.assertTrue(original.evidence.cash_handover)
            self.assertIsNone(original.evidence.recipient_ref)
            self.assertEqual(today, original.evidence.paid_on)
            self.assertEqual(40_000, original.payment.plan_amount)
            self.assertEqual(0, original.payment.cash_amount)

            service.record_allocation(
                BudgetTurn(601, "purpose", True, case_id),
                (AllocationLine(Purpose.CONTRIBUTION, 40_000, today.replace(day=1)),),
            )
            planned = store.get(case_id)
            confirmed = service.decide_from_plan_card(
                BudgetTurn(502, "yes", payment_id=case_id),
                received=True,
                version=planned.confirmation_version(),
            )
            self.assertEqual(40_000, confirmed.payment.cash_amount)
            self.assertTrue(confirmed.evidence.cash_handover)
            self.assertEqual(0, confirmed.payment.plan_amount)
            self.assertEqual(1, len(confirmed.payment.factual_lines))

    async def test_accountant_confirms_selected_batch_without_an_extra_approval(self) -> None:
        roles = BudgetRoles(502, 503, 504)
        today = date(2026, 12, 3)
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "batch.sqlite")
            service = Budget(store, UuidIdentifierGenerator(), store, roles, frozenset())
            planned = tuple(
                service.record_cash_claim(
                    BudgetTurn(601 + index, f"cash-{index}", True, local_date=today),
                    amount=10_000 + index,
                ).payment.id
                for index in range(5)
            )
            accountant = BudgetTurn(502, "batch")
            selection = service.pending_receipts(accountant)
            self.assertEqual(set(planned), {case.payment.id for case in selection})
            late = service.record_cash_claim(
                BudgetTurn(700, "later", True, local_date=today), amount=99_000
            ).payment.id
            tools = (
                Call("list_pending_receipts", {}, "list"),
                Call("confirm_receipts", {"payment_ids": [*planned, planned[0]]}, "confirm"),
                Reply("Подтверждены пять поступлений."),
            )
            output = await run_turn(
                service,
                BudgetLoop(ScriptedModel(*tools), BUDGET_TOOLS),
                FixtureReceipt(),
                accountant,
                "Подтверждаю все пять платежей из списка",
                None,
            )
            self.assertIsNone(output["inability"])
            self.assertEqual(50_010, sum(store.get(item).payment.cash_amount for item in planned))
            self.assertEqual(99_000, store.get(late).payment.plan_amount)
            again = service.confirm_receipts(BudgetTurn(502, "again"), planned)
            self.assertEqual({"already_confirmed"}, {item.status for item in again})
            self.assertTrue(all(len(store.get(item).payment.decisions) == 2 for item in planned))
            with self.assertRaises(PermissionError):
                service.confirm_receipts(BudgetTurn(601, "not-accountant", True), (late,))
            self.assertEqual(0, store.get(late).payment.cash_amount)

    async def test_accountant_expense_is_factual_and_exported_with_negative_total(self) -> None:
        from hackerspace_backend.application.budget_reports import project_incoming

        month = date(2026, 12, 1)
        paid = date(2026, 12, 3)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "expense.sqlite"
            store = SqliteBudgetStore(path)
            service = Budget(
                store, UuidIdentifierGenerator(), store, BudgetRoles(502, 503, 504), frozenset()
            )
            args: dict[str, Json] = {
                "amount": 3_800,
                "paid_on": paid.isoformat(),
                "target_month": month.isoformat(),
                "article": "Хознужды",
                "purpose": "Регулярные платежи",
                "comment": "Вода",
            }

            async def submit(turn: BudgetTurn) -> dict[str, Json]:
                model = ScriptedModel(Call("record_expense", args, "expense"), Reply("Учтено"))
                return await run_turn(
                    service,
                    BudgetLoop(model, BUDGET_TOOLS),
                    FixtureReceipt(),
                    turn,
                    "Заплатил 3800 тенге за воду в декабре",
                    None,
                )

            denied = await submit(BudgetTurn(601, "unprivileged", True, local_date=paid))
            self.assertEqual(Outcome.FORBIDDEN, denied["inability"])
            self.assertEqual((), store.expense_snapshot())
            accountant = BudgetTurn(502, "expense-message", local_date=paid)
            for _ in range(2):
                result = await submit(accountant)
                self.assertIsNone(result["inability"])
            snapshot = SqliteBudgetStore(path).expense_snapshot()
            self.assertEqual(1, len(snapshot))
            report = project_incoming(
                (), counterparties={}, period_labels={month: "22Декабрь"}, expenses=snapshot
            )
            self.assertEqual(-3_800, report.net_cash_movement)
            self.assertEqual((), report.planned_rows)
            (row,) = report.factual_rows
            self.assertEqual(
                (
                    "03.12.2026",
                    "Хознужды",
                    "Расход",
                    3_800,
                    -3_800,
                    "22Декабрь",
                    "Регулярные платежи",
                    "Факт",
                    "Вода",
                ),
                row.cells(),
            )
