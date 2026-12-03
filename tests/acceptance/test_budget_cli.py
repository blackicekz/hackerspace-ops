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
