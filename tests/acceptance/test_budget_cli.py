import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from hackerspace_agent.budget_loop import BudgetLoop, Call, Json, Outcome, Reply
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS
from hackerspace_agent.infrastructure.budget_cli import _actor, run_turn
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
