import asyncio
import json
import sqlite3
import unittest
from collections.abc import Callable
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from hackerspace_agent.budget_loop import BudgetLoop, Call, Json, Outcome, Reply, Request
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS, BudgetBridge
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import (
    AdminNotification,
    Budget,
    BudgetCase,
    BudgetRoles,
    BudgetTurn,
    ExpenseSourceConflict,
    InabilityReason,
    ReceiptEvidence,
    RecipientMismatch,
    RecipientUnknown,
)
from hackerspace_backend.application.budget_reports import project_incoming
from hackerspace_backend.domain.budget_expense import ExpensePurpose
from hackerspace_backend.domain.budget_payment import AllocationLine, Purpose, ReceiptStatus
from hackerspace_backend.domain.budget_refund import ContributionSource, RefundLimit, RefundLine
from hackerspace_backend.domain.budget_tariff import TariffVersion

from .test_budget_loop import ScriptedModel


class Identifiers:
    def new_id(self) -> str:
        return uuid4().hex


class BudgetApiTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "budget.sqlite"
        self.store = SqliteBudgetStore(self.path)
        self.budget = Budget(
            self.store,
            Identifiers(),
            self.store,
            BudgetRoles(
                accountant_id=2, administrator_id=3, events_lead_id=4, expense_recorder_id=5
            ),
            frozenset({"space-recipient", "+7 (700) 123-45-67"}),
        )
        self.payment_date = date(2026, 12, 2)

    def test_empty_dates_do_not_take_defaults_for_cash_claims_or_intermediary_reports(self) -> None:
        source = BudgetTurn(1, "cash-claim", True, local_date=self.payment_date)
        route = BudgetTurn(1, "intermediary-report", True, local_date=self.payment_date)
        cash_args: dict[str, Json] = {"amount": 50_000}
        route_args: dict[str, Json] = {
            "intermediary_id": 8,
            "asset": "KZT",
            "reported_amount": "50000",
        }

        def execute(call: Call, turn: BudgetTurn) -> Outcome:
            model = ScriptedModel(call, Reply("Проверьте данные."))
            result = asyncio.run(
                BudgetLoop(model, BUDGET_TOOLS).run(
                    Request("Запиши перевод"),
                    BudgetBridge(self.budget, turn),
                )
            )
            return result.exchanges[0].result.outcome

        for name, args, field, turn in (
            ("record_cash_claim", cash_args, "paid_on", source),
            ("record_intermediary_transfer", route_args, "period", route),
        ):
            with self.subTest(tool=name):
                self.assertEqual(
                    Outcome.CLARIFY, execute(Call(name, {**args, field: ""}, "empty"), turn)
                )
                self.assertEqual((), self.store.snapshot())
                with closing(sqlite3.connect(self.path)) as connection:
                    self.assertEqual(
                        [], connection.execute("SELECT id FROM budget_intermediary").fetchall()
                    )
        self.assertEqual(
            Outcome.OK, execute(Call("record_cash_claim", cash_args, "omitted-date"), source)
        )
        (cash,) = self.store.snapshot()
        self.assertEqual(self.payment_date, cash.evidence.paid_on)
        self.assertEqual(
            Outcome.OK,
            execute(Call("record_intermediary_transfer", route_args, "omitted-period"), route),
        )
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                [(None,)], connection.execute("SELECT period FROM budget_intermediary").fetchall()
            )
        self.assertEqual((cash,), self.store.snapshot())
        allocation = BudgetTurn(1, "allocate", True, payment_id=cash.payment.id)
        line: dict[str, Json] = {"purpose": "donation", "amount": 50_000}
        self.assertEqual(
            Outcome.CLARIFY,
            execute(
                Call("record_allocation", {"lines": [{**line, "period": ""}]}, "empty-period"),
                allocation,
            ),
        )
        self.assertEqual((cash,), self.store.snapshot())
        self.assertEqual(
            Outcome.OK,
            execute(
                Call("record_allocation", {"lines": [line]}, "omitted-period"),
                allocation,
            ),
        )

    def test_undeclared_payment_tool_arguments_never_write_financial_state(self) -> None:
        claim = self.budget.record_assertion(
            BudgetTurn(1, "claimed-receipt", True),
            ReceiptEvidence(50_000, self.payment_date, "space-recipient"),
        )
        accountant = BudgetTurn(2, "accountant-action", payment_id=claim.payment.id)
        for call in (
            Call("mark_not_received", {"received": True}, "invalid-nonreceipt"),
            Call(
                "record_allocation",
                {
                    "lines": [
                        {
                            "purpose": "donation",
                            "amount": 50_000,
                            "received": True,
                        }
                    ]
                },
                "invalid-allocation",
            ),
        ):
            with self.subTest(call=call.name):
                loop = BudgetLoop(ScriptedModel(call, Reply("Уточните.")), BUDGET_TOOLS)
                result = asyncio.run(
                    loop.run(Request("Проверь платёж"), BudgetBridge(self.budget, accountant))
                )
                rejected = result.exchanges[0].result
                self.assertEqual(Outcome.CLARIFY, rejected.outcome)
                field = "received" if call.name == "mark_not_received" else "lines[0].received"
                self.assertEqual({"reason": "undeclared_argument", "field": field}, rejected.data)
                self.assertEqual((claim,), self.store.snapshot())
                self.assertEqual((), self.store.notifications())
        valid = BudgetLoop(
            ScriptedModel(Call("mark_not_received", {}, "valid-nonreceipt"), Reply("Не получено.")),
            BUDGET_TOOLS,
        )
        result = asyncio.run(
            valid.run(Request("Не получено"), BudgetBridge(self.budget, accountant))
        )
        self.assertEqual(Outcome.OK, result.exchanges[0].result.outcome)
        payment = self.store.get(claim.payment.id).payment
        self.assertEqual(ReceiptStatus.NOT_RECEIVED, payment.decision.status)
        self.assertEqual(0, payment.cash_amount)

    def test_accountant_records_dnd_batch_and_projects_master_held_turnover(self) -> None:
        args: dict[str, Json] = {
            "paid_on": "2026-12-01",
            "target_month": "2026-12-01",
            "cash_location": "game_master",
            "master": "@test_master",
            "lines": [{"player": "@test_player", "amount": 12000}],
        }
        call = Call("record_dnd_collection", args, "dnd")
        accountant = BudgetTurn(2, "dnd-report", local_date=self.payment_date)
        guest = BudgetTurn(1, "guest-dnd", local_date=self.payment_date)
        self.assertEqual(
            Outcome.FORBIDDEN, asyncio.run(BudgetBridge(self.budget, guest).execute(call)).outcome
        )
        for _ in range(2):
            result = asyncio.run(BudgetBridge(self.budget, accountant).execute(call))
            self.assertEqual(Outcome.OK, result.outcome)
            self.assertEqual(12000, result.data["turnover_kzt"])

        reopened = SqliteBudgetStore(self.path)
        month = date(2026, 12, 1)
        report = project_incoming(
            reopened.snapshot(),
            counterparties={},
            period_labels={month: "22Декабрь"},
            dnd_collections=reopened.dnd_snapshot(),
        )
        self.assertEqual((), reopened.snapshot())
        self.assertEqual(12000, reopened.dnd_snapshot()[0].turnover)
        self.assertEqual(0, report.net_cash_movement)
        (row,) = report.factual_rows
        self.assertEqual(
            (
                "01.12.2026",
                "@test_player",
                "Приход",
                12000,
                12000,
                "22Декабрь",
                "D&D",
                "Факт",
                "@test_master",
            ),
            row.cells(),
        )

    def test_expense_uses_receipt_date_amount_and_default_target_month(self) -> None:
        attachment: dict[str, Json] = {
            "recipient": "supplier",
            "date": "2026-12-01",
            "amount": "2700",
            "currency": "KZT",
        }
        data: dict[str, Json] = {
            "article": "Хознужды",
            "purpose": "Регулярные платежи",
            "comment": "Туалетная бумага",
        }
        for actor, target in ((1, None), (2, None), (3, None), (5, "2026-11-01")):
            turn = BudgetTurn(
                actor, str((actor, target)), is_resident=True, local_date=self.payment_date
            )
            args = {**data, **({"target_month": target} if target else {})}
            result = asyncio.run(
                BudgetBridge(self.budget, turn, attachment).execute(
                    Call("record_expense", args, "expense")
                )
            )
            self.assertEqual(Outcome.OK if actor in {2, 5} else Outcome.FORBIDDEN, result.outcome)
        expenses = self.store.expense_snapshot()
        self.assertCountEqual(
            [(2700, "2026-12-01", "2026-12-01"), (2700, "2026-12-01", "2026-11-01")],
            [
                (row.amount, row.paid_on.isoformat(), row.target_month.isoformat())
                for row in expenses
            ],
        )
        self.assertEqual((), self.store.snapshot())

    def test_direct_expense_defaults_target_month_and_replays_normalized_details(self) -> None:
        turn = BudgetTurn(5, "expense-source", local_date=self.payment_date)

        def record(target: date | None = None) -> str:
            return self.budget.record_expense(
                turn,
                paid_on=self.payment_date,
                amount=3200,
                article="Интернет",
                purpose=ExpensePurpose.REGULAR,
                target_month=target,
            ).id

        original = self.budget.record_expense(
            turn,
            paid_on=self.payment_date,
            amount=3200,
            article="Интернет",
            purpose=ExpensePurpose.REGULAR,
        )
        self.assertEqual(date(2026, 12, 1), original.target_month)
        self.assertEqual(original.id, record(date(2026, 12, 1)))
        with self.assertRaises(ExpenseSourceConflict):
            record(date(2026, 11, 1))
        self.assertEqual((original,), self.store.expense_snapshot())

    def test_receipt_supplies_expense_amount_only_when_field_is_omitted(self) -> None:
        attachment: dict[str, Json] = {"date": "2026-12-02", "amount": "3200", "currency": "KZT"}
        base: dict[str, Json] = {"article": "Интернет", "purpose": "Регулярные платежи"}
        turn = BudgetTurn(5, "expense-with-attachment", local_date=self.payment_date)
        for amount in (None, True, "3200", 0, 1.5):
            with self.subTest(amount=amount):
                model = ScriptedModel(
                    Call("record_expense", {**base, "amount": amount}, "invalid"),
                    Reply("Расход записан."),
                )
                result = asyncio.run(
                    BudgetLoop(model, BUDGET_TOOLS).run(
                        Request("Запиши расход"),
                        BudgetBridge(self.budget, turn, attachment),
                    )
                )
                invalid = result.exchanges[0].result
                self.assertEqual(Outcome.CLARIFY, invalid.outcome)
                self.assertEqual({"reason": "invalid_argument", "field": "amount"}, invalid.data)
                self.assertNotIn("Расход записан", result.reply)
                self.assertEqual((), self.store.expense_snapshot())
        result = asyncio.run(
            BudgetLoop(
                ScriptedModel(Call("record_expense", base, "omitted-amount")),
                BUDGET_TOOLS,
            ).run(Request("Запиши расход"), BudgetBridge(self.budget, turn, attachment))
        )
        self.assertEqual(Outcome.OK, result.exchanges[0].result.outcome)
        (expense,) = self.store.expense_snapshot()
        self.assertEqual(3200, expense.amount)
        self.assertEqual(self.payment_date, expense.paid_on)
        self.assertEqual((), self.store.snapshot())

    def test_expense_clarification_and_refusal_cannot_become_model_success(self) -> None:
        args: dict[str, Json] = {
            "amount": 3200,
            "paid_on": "2026-12-02",
            "article": "Интернет",
            "purpose": "Регулярные платежи",
        }
        for actor, supplied, outcome, message in (
            (2, {**args, "paid_on": None}, Outcome.CLARIFY, "дату оплаты"),
            (1, args, Outcome.FORBIDDEN, "недоступна"),
        ):
            with self.subTest(actor=actor):
                model = ScriptedModel(
                    Call("record_expense", supplied, "expense"), Reply("Расход записан.")
                )
                turn = BudgetTurn(actor, f"expense-{actor}", local_date=self.payment_date)
                result = asyncio.run(
                    BudgetLoop(model, BUDGET_TOOLS).run(
                        Request("Оплатил интернет"), BudgetBridge(self.budget, turn)
                    )
                )
                self.assertEqual(outcome, result.exchanges[-1].result.outcome)
                self.assertIn(message, result.reply)
                self.assertNotIn("Расход записан", result.reply)
                self.assertEqual(1, len(model.requests))
                self.assertEqual((), self.store.expense_snapshot())

    def test_expense_recorder_does_not_get_primary_accountant_permissions(self) -> None:
        recorder = BudgetTurn(5, "expense-recorder", is_resident=True, local_date=self.payment_date)
        bridge = BudgetBridge(self.budget, recorder)
        self.assertEqual(
            ["expense_recorder", "resident"], asyncio.run(bridge.read_context())["roles"]
        )
        self.assertEqual(
            Outcome.FORBIDDEN,
            asyncio.run(bridge.execute(Call("list_pending_receipts", {}, "pending"))).outcome,
        )
        with self.assertRaises(PermissionError):
            self.budget.record_refund(
                recorder, amount=1000, paid_on=self.payment_date, recipient="test"
            )

    def test_resident_proposes_split_and_only_accountant_confirms(self) -> None:
        claim = self.budget.record_assertion(
            BudgetTurn(1, "receipt", is_resident=True, actor_label="@resident"),
            ReceiptEvidence(60_000, self.payment_date, "space-recipient", payer_label="Bank name"),
        )
        case_id = claim.payment.id
        resident = BudgetTurn(1, "resident-split", is_resident=True, payment_id=case_id)
        accountant = BudgetTurn(2, "accountant-reply", payment_id=case_id)
        month = date(2026, 12, 1)
        contribution = AllocationLine(
            Purpose.CONTRIBUTION, 40_000, month, "resident-1", "resident-plus"
        )
        donation = AllocationLine(Purpose.DONATION, 20_000, month)
        proposed = self.budget.record_allocation(
            resident, (contribution, AllocationLine(Purpose.DONATION, 20_000, date(2026, 11, 1)))
        )
        self.assertEqual((contribution, donation), proposed.payment.candidate)
        self.assertEqual(60_000, proposed.payment.plan_amount)
        self.assertEqual((), self.store.notifications())

        with self.assertRaises(PermissionError):
            self.budget.record_receipt_decision(resident, ReceiptStatus.CONFIRMED)
        self.budget.report_inability(resident, InabilityReason.FORBIDDEN)
        self.assertEqual(
            (AdminNotification(3, "resident-split", case_id, InabilityReason.FORBIDDEN),),
            SqliteBudgetStore(self.path).notifications(),
        )
        self.assertEqual(proposed, self.budget.read_case(accountant))

        labels = {month: "22Декабрь"}
        parties: dict[str, str] = {}
        planned = project_incoming(
            self.store.snapshot(), counterparties=parties, period_labels=labels
        )
        self.assertEqual(60_000, planned.claimed_amount)
        self.assertEqual(
            [(40_000, month, "План"), (20_000, month, "План")],
            [(row.amount, row.target_month, row.status) for row in planned.planned_rows],
        )
        self.assertEqual((), planned.factual_rows)
        confirmed = self.budget.record_receipt_decision(
            accountant,
            ReceiptStatus.CONFIRMED,
            received_amount=60_000,
            received_on=self.payment_date,
        )
        self.assertEqual(60_000, confirmed.payment.cash_amount)
        pending = project_incoming(
            self.store.snapshot(), counterparties=parties, period_labels=labels
        )
        self.assertEqual(60_000, pending.confirmed_unallocated)
        self.assertEqual((), pending.factual_rows)

        donation = AllocationLine(Purpose.DONATION, 20_000, month, comment="Workshop")
        agreed = self.budget.record_allocation(accountant, (contribution, donation))
        reopened = SqliteBudgetStore(self.path)
        self.assertEqual(agreed, reopened.get(case_id))
        report = project_incoming(reopened.snapshot(), counterparties=parties, period_labels=labels)
        self.assertEqual(60_000, report.confirmed_amount)
        self.assertEqual(0, report.confirmed_unallocated)
        self.assertEqual(
            {(month, Purpose.CONTRIBUTION): 40_000, (month, Purpose.DONATION): 20_000},
            report.period_totals(),
        )
        self.assertEqual(
            (
                "02.12.2026",
                "@resident",
                "Приход",
                20_000,
                20_000,
                "22Декабрь",
                "Донат",
                "Факт",
                "Workshop",
            ),
            report.factual_rows[1].cells(),
        )

    def test_allocation_tool_clears_refund_limits_and_protects_linked_refunds(self) -> None:
        month = self.payment_date.replace(day=1)
        case = self.budget.record_assertion(
            BudgetTurn(1, "limit-test-receipt", True),
            ReceiptEvidence(25_000, self.payment_date, "space-recipient"),
        )
        payment_id = case.payment.id
        accountant = BudgetTurn(2, "set-limit", payment_id=payment_id)
        self.budget.record_allocation(
            accountant, (AllocationLine(Purpose.CONTRIBUTION, 25_000, month, "1"),)
        )
        self.budget.confirm_receipts(BudgetTurn(2, "received-for-limit"), (payment_id,))
        source = ContributionSource(payment_id, 0)
        limit = RefundLimit(source, 10_000, "cap")
        self.budget.set_refund_limit(accountant, limit)
        payout = self.budget.record_refund(
            BudgetTurn(2, "payout"), amount=5_000, paid_on=self.payment_date, recipient="test"
        )
        refund_lines = (RefundLine(source, 5_000),)

        def edit(period: str, ref: str) -> Outcome:
            return asyncio.run(
                BudgetBridge(self.budget, BudgetTurn(2, ref, payment_id=payment_id)).execute(
                    Call(
                        "record_allocation",
                        {
                            "lines": [
                                {
                                    "purpose": "contribution",
                                    "amount": 25_000,
                                    "period": period,
                                    "resident_id": "1",
                                }
                            ],
                            "reason": "test period correction",
                        },
                        ref,
                    )
                )
            ).outcome

        self.assertEqual(Outcome.OK, edit("2026-11-01", "new-month"))
        changed = self.store.get(payment_id)
        self.assertEqual(date(2026, 11, 1), changed.payment.factual_lines[0].period)
        with self.assertRaisesRegex(ValueError, "agreed source limit"):
            self.budget.allocate_refund(accountant, payout.id, refund_lines)
        self.budget.set_refund_limit(accountant, limit)
        self.budget.allocate_refund(accountant, payout.id, refund_lines)
        self.assertEqual(Outcome.OK, edit("2026-11-01", "identical-split"))
        self.assertEqual(Outcome.CLARIFY, edit("2026-10-01", "blocked-month"))
        self.assertEqual(changed, self.store.get(payment_id))
        self.budget.allocate_refund(accountant, payout.id, refund_lines)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                [("new-month", "test period correction")],
                connection.execute(
                    "SELECT source_ref, reason FROM budget_allocation_edit WHERE payment_id = ?",
                    (payment_id,),
                ).fetchall(),
            )

    def test_refund_affects_cash_before_allocation_and_caps_reversals(self) -> None:
        accountant = BudgetTurn(2, "receipt")
        case = self.budget.record_assertion(
            accountant, ReceiptEvidence(25_000, self.payment_date, "space-recipient")
        )
        case_id = case.payment.id
        accountant = BudgetTurn(2, "decision", payment_id=case_id)
        month = date(2026, 12, 1)
        self.budget.record_allocation(
            accountant, (AllocationLine(Purpose.CONTRIBUTION, 25_000, month, "resident"),)
        )
        self.budget.record_receipt_decision(
            accountant,
            ReceiptStatus.CONFIRMED,
            received_amount=25_000,
            received_on=self.payment_date,
        )
        payout_turn = BudgetTurn(2, "payout")
        payout_date = date(2026, 12, 20)
        refund = self.budget.record_refund(
            payout_turn, amount=10_000, paid_on=payout_date, recipient="payer"
        )
        self.assertEqual(
            refund,
            self.budget.record_refund(
                payout_turn, amount=10_000, paid_on=payout_date, recipient="payer"
            ),
        )

        def report_after_reopen() -> tuple[int, list[int]]:
            cases, refunds = SqliteBudgetStore(self.path).report_snapshot()
            report = project_incoming(
                cases,
                refunds=refunds,
                counterparties={case_id: "@resident"},
                period_labels={month: "22Декабрь"},
            )
            return report.net_cash_movement, [row.amount for row in report.factual_rows]

        self.assertEqual((15_000, [25_000]), report_after_reopen())
        source = ContributionSource(case_id, 0)
        bridge = BudgetBridge(self.budget, accountant)

        async def allocate_via_agent_api() -> None:
            limit = await bridge.execute(
                Call("set_refund_limit", {"position": 0, "amount": 15_000}, "limit")
            )
            self.assertEqual(Outcome.OK, limit.outcome)
            for _ in range(2):
                allocated = await bridge.execute(
                    Call(
                        "allocate_refund",
                        {"refund_id": refund.id, "lines": [{"position": 0, "amount": 10_000}]},
                        "allocate",
                    )
                )
                self.assertEqual(Outcome.OK, allocated.outcome)

        asyncio.run(allocate_via_agent_api())
        self.assertEqual((15_000, [25_000, -10_000]), report_after_reopen())
        second = self.budget.record_refund(
            BudgetTurn(2, "another-payout"), amount=6_000, paid_on=payout_date, recipient="payer"
        )
        with self.assertRaises(ValueError):
            self.budget.allocate_refund(accountant, second.id, (RefundLine(source, 6_000),))
        self.assertEqual((9_000, [25_000, -10_000]), report_after_reopen())

    def test_bridge_binds_case_and_actor_from_trusted_turn(self) -> None:
        async def exercise() -> None:
            guest = BudgetBridge(self.budget, BudgetTurn(5, "guest-receipt"))
            outcome = await guest.execute(
                Call(
                    "record_claim",
                    {"amount": 25_000, "paid_on": "2026-12-02", "recipient": "space-recipient"},
                    "model-claim",
                )
            )
            self.assertEqual(Outcome.OK, outcome.outcome)
            self.assertIsNotNone(guest.payment_id)
            spoofed = await guest.execute(
                Call(
                    "confirm_receipt",
                    {"amount": 25_000, "received_on": "2026-12-02", "actor_id": 2},
                    "model-confirm",
                )
            )
            self.assertEqual(Outcome.CLARIFY, spoofed.outcome)
            self.assertEqual("actor_id", spoofed.data["field"])
            denied = await guest.execute(
                Call(
                    "confirm_receipt",
                    {"amount": 25_000, "received_on": "2026-12-02"},
                    "guest-confirm",
                )
            )
            self.assertEqual(Outcome.FORBIDDEN, denied.outcome)
            accountant = BudgetBridge(
                self.budget, BudgetTurn(2, "accountant", payment_id=guest.payment_id)
            )
            confirmed = await accountant.execute(
                Call(
                    "confirm_receipt",
                    {"amount": 25_000, "received_on": "2026-12-02"},
                    "model-confirm-true",
                )
            )
            self.assertEqual(Outcome.OK, confirmed.outcome)
            self.assertEqual(25_000, confirmed.data["confirmed_amount"])

        asyncio.run(exercise())

    def test_context_exposes_tariffs_and_only_recorded_months(self) -> None:
        starts = date(2026, 11, 1)
        service = Budget(
            self.store,
            Identifiers(),
            self.store,
            BudgetRoles(2, 3, 4),
            frozenset({"space-recipient"}),
            (TariffVersion("resident-plus", "Резидент+", 40_000, starts),),
        )
        payment = service.record_assertion(
            BudgetTurn(1, "receipt", True),
            ReceiptEvidence(40_000, self.payment_date, "space-recipient"),
        ).payment
        month = date(2026, 12, 1)
        resident = BudgetTurn(1, "resident", True, payment.id, self.payment_date)
        proposal = service.record_allocation(
            resident,
            (
                AllocationLine(
                    Purpose.CONTRIBUTION, 40_000, month, tariff_version_id="resident-plus"
                ),
            ),
        ).payment
        accountant = BudgetTurn(2, "accountant", payment_id=payment.id)
        service.record_allocation(accountant, proposal.candidate)
        service.record_receipt_decision(
            accountant,
            ReceiptStatus.CONFIRMED,
            received_amount=40_000,
            received_on=self.payment_date,
        )
        context = asyncio.run(BudgetBridge(service, resident).read_context())
        self.assertEqual(
            [{"id": "resident-plus", "name": "Резидент+", "amount": 40_000}], context["tariffs"]
        )
        self.assertEqual({"2026-12": 40_000}, context["contributions_by_month"])

    def test_repeat_claim_uses_evidence_identity(self) -> None:
        receipt = ReceiptEvidence(25_000, self.payment_date, "space-recipient", "bank-ref-1")
        initial = self.budget.record_assertion(BudgetTurn(1, "receipt", True), receipt)
        repeat = self.budget.record_assertion(BudgetTurn(1, "forwarded", True), receipt)
        self.assertEqual(initial, repeat)
        same_amount = ReceiptEvidence(25_000, self.payment_date, "space-recipient", "bank-ref-2")
        another = self.budget.record_assertion(BudgetTurn(1, "another", True), same_amount)
        self.assertNotEqual(initial.payment.id, another.payment.id)

    def test_record_claim_tool_replay_can_return_an_existing_cash_case(self) -> None:
        turn = BudgetTurn(
            1, "cash-replayed-as-receipt", is_resident=True, local_date=self.payment_date
        )
        cash = self.budget.record_cash_claim(turn, amount=40_000)
        attachment: dict[str, Json] = {
            "amount": "50000",
            "date": self.payment_date.isoformat(),
            "currency": "KZT",
            "recipient": "space-recipient",
        }
        route = BudgetBridge(self.budget, turn, attachment)
        result = asyncio.run(route.execute(Call("record_claim", {}, "bank-replay")))
        self.assertEqual(Outcome.OK, result.outcome)
        self.assertEqual("cash", result.data["method"])
        self.assertEqual(cash.payment.id, result.data["case_id"])
        self.assertEqual(40_000, result.data["claimed_amount"])
        self.assertEqual((cash,), self.store.snapshot())

    def test_receipt_tool_replays_source_but_reconciles_evidence_from_a_new_source(self) -> None:
        for actor, operation in (
            (1, self.budget.record_assertion),
            (2, self.budget.record_known_receipt),
        ):
            with self.subTest(actor=actor):
                turn = BudgetTurn(actor, f"receipt-{actor}", is_resident=True)
                evidence = ReceiptEvidence(
                    25_000, self.payment_date, "space-recipient", f"bank-{actor}", "Synthetic payer"
                )
                stored = operation(turn, evidence)
                conflicting = ReceiptEvidence(
                    30_000, self.payment_date, "space-recipient", f"bank-{actor}", "Synthetic payer"
                )
                self.assertEqual(stored, operation(turn, conflicting))
                with self.assertRaisesRegex(ValueError, "manual reconciliation"):
                    operation(BudgetTurn(actor, f"forwarded-{actor}", True), conflicting)
                self.assertEqual(stored, self.store.get(stored.payment.id))

    def test_unknown_or_incorrect_recipient_does_not_create_a_claim(self) -> None:
        resident = BudgetTurn(1, "receipt", is_resident=True)
        with self.assertRaises(RecipientUnknown):
            self.budget.record_assertion(resident, ReceiptEvidence(25_000, self.payment_date, None))
        with self.assertRaises(RecipientMismatch):
            self.budget.record_assertion(
                resident, ReceiptEvidence(25_000, self.payment_date, "another-recipient")
            )
        self.assertEqual((), self.store.notifications())

    def test_receipt_resent_by_credited_resident_preserves_original_payer(self) -> None:
        evidence = ReceiptEvidence(
            25_000, self.payment_date, "space-recipient", "bank-ref", "Original payer"
        )
        claimed = self.budget.record_assertion(BudgetTurn(1, "original", True), evidence)
        case_id = claimed.payment.id
        accountant = BudgetTurn(2, "confirm", payment_id=case_id)
        allocation = (
            AllocationLine(Purpose.CONTRIBUTION, 25_000, date(2026, 12, 1), resident_id="8"),
        )
        self.budget.record_allocation(accountant, allocation)
        self.budget.record_receipt_decision(
            accountant,
            ReceiptStatus.CONFIRMED,
            received_amount=25_000,
            received_on=self.payment_date,
        )
        beneficiary = BudgetTurn(8, "forwarded", True, case_id)
        repeated = self.budget.record_assertion(beneficiary, evidence)
        self.assertEqual(case_id, repeated.payment.id)
        self.assertEqual(1, repeated.submitted_by)
        self.assertEqual("Original payer", repeated.evidence.payer_label)
        self.assertEqual(allocation, self.budget.read_case(beneficiary).payment.factual_lines)
        with self.assertRaises(PermissionError):
            self.budget.record_allocation(beneficiary, allocation)
        with self.assertRaises(ValueError):
            self.budget.record_assertion(BudgetTurn(9, "unrelated", True), evidence)
        self.assertEqual((repeated,), self.store.snapshot())
        self.store.observe_telegram_identity(8, "beneficiary", resident=True)
        month = date(2026, 12, 1)
        report = project_incoming(
            self.store.snapshot(),
            counterparties={case_id: "@payer"},
            period_labels={month: "22Декабрь"},
            resident_names=self.store.resident_display_names(),
        )
        self.assertEqual("@beneficiary", report.factual_rows[0].cells()[1])
        self.assertEqual({month: 25_000}, self.budget.contribution_history(beneficiary))
        self.assertEqual({}, self.budget.contribution_history(BudgetTurn(1, "check", True)))

    def test_receipt_for_configured_recipient_cannot_create_intermediary_route(self) -> None:
        async def replay() -> None:
            turn = BudgetTurn(1, "direct-receipt", True)
            receipt: dict[str, Json] = {
                "recipient": "space-recipient",
                "amount": "50000",
                "currency": "KZT",
                "date": self.payment_date.isoformat(),
            }
            bridge = BudgetBridge(self.budget, turn, receipt)
            self.assertEqual("space", (await bridge.read_context())["receipt_destination"])
            route = await bridge.execute(
                Call(
                    "record_intermediary_transfer",
                    {"intermediary_id": 2, "asset": "KZT", "reported_amount": "50000"},
                    "wrong-tool",
                )
            )
            self.assertEqual(Outcome.CLARIFY, route.outcome)
            self.assertEqual("direct_space_receipt", route.data["reason"])
            self.assertNotIn("route_id", route.data)
            claim = await bridge.execute(Call("record_claim", {}, "direct"))
            self.assertEqual(Outcome.OK, claim.outcome)
            (case,) = self.store.snapshot()
            self.assertEqual(50_000, case.payment.claimed_amount)
            self.assertEqual(ReceiptStatus.CLAIMED, case.payment.decision.status)

            conflicting = BudgetBridge(
                self.budget, turn, {**receipt, "recipient_account": "different-account"}
            )
            self.assertEqual("different", (await conflicting.read_context())["receipt_destination"])
            rejected = await conflicting.execute(Call("record_claim", {}, "different"))
            self.assertEqual("recipient_mismatch", rejected.data["reason"])

        asyncio.run(replay())

    def test_intermediary_route_creates_only_the_space_receipt(self) -> None:
        month = date(2026, 12, 1)
        resident = BudgetTurn(1, "first-leg", True)
        self.store.observe_telegram_identity(8, "intermediary", resident=True)
        report = Call(
            "record_intermediary_transfer",
            {
                "intermediary_username": "@intermediary",
                "asset": "USDT",
                "reported_amount": "50",
                "period": month.isoformat(),
            },
            "first-leg",
        )
        result = asyncio.run(BudgetBridge(self.budget, resident).execute(report))
        self.assertEqual(Outcome.OK, result.outcome)
        route_id = str(result.data["route_id"])
        self.assertEqual((), self.store.snapshot())
        route = SqliteBudgetStore(self.path).get_intermediary(route_id)
        self.assertEqual(8, route.intermediary_id)

        intermediary = BudgetTurn(8, "space-leg", True)
        evidence = ReceiptEvidence(25_000, self.payment_date, "space-recipient", "actual-bank-id")
        with self.assertRaises(PermissionError):
            self.budget.record_assertion(resident, evidence, route_id=route.id)
        onward = BudgetBridge(self.budget, intermediary)
        actual = asyncio.run(
            onward.execute(
                Call(
                    "record_claim",
                    {
                        "route_id": route.id,
                        "amount": 25_000,
                        "paid_on": self.payment_date.isoformat(),
                        "recipient": "space-recipient",
                        "transaction_ref": "actual-bank-id",
                    },
                    "onward-receipt",
                )
            )
        )
        self.assertEqual(Outcome.OK, actual.outcome)
        self.assertEqual("proposed", actual.data["allocation_state"])
        self.assertEqual(
            [
                {
                    "position": 0,
                    "purpose": "contribution",
                    "amount": 25_000,
                    "period": month.isoformat(),
                    "resident_id": "1",
                    "tariff_version_id": None,
                    "comment": "",
                }
            ],
            actual.data["lines"],
        )
        (claim,) = self.store.snapshot()
        self.assertEqual(0, claim.payment.cash_amount)
        self.assertEqual((), claim.payment.agreed)
        replay = self.budget.record_assertion(intermediary, evidence, route_id=route.id)
        self.assertEqual(claim, replay)
        repeated_route = asyncio.run(BudgetBridge(self.budget, resident).execute(report))
        self.assertEqual(Outcome.OK, repeated_route.outcome)
        self.assertEqual(
            {"route_id": route_id, "status": "awaiting_space_transfer"}, repeated_route.data
        )
        self.assertEqual((claim,), self.store.snapshot())
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                [(route_id, claim.payment.id)],
                connection.execute("SELECT id, case_id FROM budget_intermediary").fetchall(),
            )
        with self.assertRaises(ValueError):
            self.budget.record_assertion(
                BudgetTurn(8, "different-leg", True),
                ReceiptEvidence(25_000, self.payment_date, "space-recipient", "other-bank-id"),
                route_id=route.id,
            )

        accountant = BudgetTurn(2, "confirmation", payment_id=claim.payment.id)
        self.budget.record_allocation(accountant, claim.payment.candidate)
        final = self.budget.record_receipt_decision(
            accountant,
            ReceiptStatus.CONFIRMED,
            received_amount=25_000,
            received_on=self.payment_date,
        )
        self.assertEqual((final,), self.store.snapshot())
        self.assertEqual(25_000, final.payment.cash_amount)
        self.assertEqual({month: 25_000}, self.budget.contribution_history(resident))

    def test_record_claim_replay_cannot_attach_a_new_route_to_an_existing_payment(self) -> None:
        route = self.budget.record_intermediary(
            BudgetTurn(1, "intermediary-source", True),
            intermediary_id=8,
            asset="KZT",
            reported_amount="25000",
            period=self.payment_date.replace(day=1),
        )
        turn = BudgetTurn(8, "original-bank-receipt", True)
        evidence = ReceiptEvidence(25_000, self.payment_date, "space-recipient", "original-bank")
        existing = self.budget.record_assertion(turn, evidence)
        args: dict[str, Json] = {
            "amount": 25_000,
            "paid_on": self.payment_date.isoformat(),
            "recipient": "space-recipient",
            "transaction_ref": "original-bank",
            "route_id": route.id,
        }
        call = Call("record_claim", args, "attach-route")
        for source in (turn.source_ref, "forwarded-bank-receipt"):
            checked = asyncio.run(
                BudgetBridge(self.budget, BudgetTurn(8, source, True)).execute(call)
            )
            self.assertEqual(Outcome.CLARIFY, checked.outcome)
            self.assertIn("manual reconciliation with the route", str(checked.data["detail"]))
            self.assertEqual((existing,), self.store.snapshot())
            self.assertEqual(route, self.store.get_intermediary(route.id))
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertIsNone(
                connection.execute(
                    "SELECT case_id FROM budget_intermediary WHERE id = ?", (route.id,)
                ).fetchone()[0]
            )

    def test_batch_receipt_tool_retry_preserves_committed_decisions_after_partial_io_failure(
        self,
    ) -> None:
        cases = [
            self.budget.record_assertion(
                BudgetTurn(1, f"batch-claim-{n}", True),
                ReceiptEvidence(1000 * n, self.payment_date, "space-recipient", f"bank-{n}"),
            )
            for n in (1, 2, 3)
        ]
        ids = [case.payment.id for case in cases]
        payment_ids: list[Json] = list(ids)
        call = Call("confirm_receipts", {"payment_ids": payment_ids}, "batch")
        store_update = self.store.update

        def fail_on_second(
            payment_id: str, change: Callable[[BudgetCase], BudgetCase]
        ) -> BudgetCase:
            if payment_id == ids[1]:
                raise OSError("synthetic second payment failure")
            return store_update(payment_id, change)

        turn = BudgetTurn(2, "batch-source")
        bridge = BudgetBridge(self.budget, turn)
        with patch.object(self.store, "update", side_effect=fail_on_second):
            first_attempt = asyncio.run(bridge.execute(call))
        self.assertEqual(Outcome.FAILED, first_attempt.outcome)
        self.assertEqual({}, first_attempt.data)
        first_paid = self.store.get(ids[0])
        self.assertEqual(1000, first_paid.payment.cash_amount)
        self.assertEqual(cases[1:], [self.store.get(key) for key in ids[1:]])

        repeated = asyncio.run(bridge.execute(call))
        self.assertEqual(Outcome.OK, repeated.outcome)
        results = repeated.data["results"]
        assert isinstance(results, list)
        self.assertEqual(
            ["confirmed"] * 3, [row["status"] for row in results if isinstance(row, dict)]
        )
        new_turn = asyncio.run(
            BudgetBridge(self.budget, BudgetTurn(2, "batch-retry")).execute(call)
        )
        others = new_turn.data["results"]
        assert isinstance(others, list)
        self.assertEqual(
            ["already_confirmed"] * 3, [row["status"] for row in others if isinstance(row, dict)]
        )
        self.assertEqual(first_paid, self.store.get(ids[0]))
        self.assertEqual([2, 2, 2], [len(self.store.get(key).payment.decisions) for key in ids])
        self.assertEqual(
            [1000, 2000, 3000], [self.store.get(key).payment.cash_amount for key in ids]
        )

    def test_matching_known_receipt_keeps_previously_confirmed_amount(self) -> None:
        original = ReceiptEvidence(
            25_000, self.payment_date, "space-recipient", "matched-original", "Synthetic payer"
        )
        self.budget.record_assertion(BudgetTurn(1, "original-receipt", True), original)
        (case,) = self.store.snapshot()
        confirmed = self.budget.record_receipt_decision(
            BudgetTurn(2, "decision", payment_id=case.payment.id),
            ReceiptStatus.CONFIRMED,
            received_amount=30_000,
            received_on=self.payment_date,
        )
        bridge = BudgetBridge(self.budget, BudgetTurn(2, "new-source-known-receipt"))
        result = asyncio.run(
            bridge.execute(
                Call(
                    "record_known_receipt",
                    {
                        "amount": 25_000,
                        "received_on": self.payment_date.isoformat(),
                        "recipient": "space-recipient",
                        "transaction_ref": "matched-original",
                        "payer_label": "Synthetic payer",
                    },
                    "matching-evidence",
                )
            )
        )
        self.assertEqual(Outcome.OK, result.outcome)
        self.assertEqual(case.payment.id, result.data["case_id"])
        self.assertEqual(25_000, result.data["claimed_amount"])
        self.assertEqual(30_000, result.data["confirmed_amount"])
        self.assertEqual((confirmed,), self.store.snapshot())

    def test_accountant_manual_receipt_is_confirmed_and_repeat_is_one_payment(self) -> None:
        accountant = BudgetTurn(2, "known-receipt")
        evidence = ReceiptEvidence(
            25_000, self.payment_date, "space-recipient", "bank-known", "Payer"
        )
        with self.assertRaises(PermissionError):
            self.budget.record_known_receipt(BudgetTurn(1, "not-accountant", True), evidence)
        claimed = self.budget.record_assertion(BudgetTurn(1, "claim", True), evidence)

        bridge = BudgetBridge(self.budget, accountant)
        result = asyncio.run(
            bridge.execute(
                Call(
                    "record_known_receipt",
                    {
                        "amount": 25_000,
                        "received_on": self.payment_date.isoformat(),
                        "transaction_ref": "bank-known",
                        "recipient": "space-recipient",
                        "payer_label": "Payer",
                    },
                    "known",
                )
            )
        )
        self.assertEqual(Outcome.OK, result.outcome)
        self.assertEqual(claimed.payment.id, bridge.payment_id)
        merged = self.budget.record_known_receipt(accountant, evidence)
        self.assertEqual(25_000, merged.payment.cash_amount)
        self.assertEqual((), merged.payment.factual_lines)
        direct = self.budget.record_known_receipt(
            BudgetTurn(2, "direct"),
            ReceiptEvidence(15_000, self.payment_date, None, payer_label="Another payer"),
        )
        statuses = tuple(decision.status for decision in direct.payment.decisions)
        self.assertEqual((ReceiptStatus.CONFIRMED,), statuses)
        self.assertEqual(2, len(self.store.snapshot()))

    def test_accountant_attachment_confirms_same_claim_by_fingerprint(self) -> None:
        evidence: dict[str, Json] = {
            "amount": "25000",
            "date": self.payment_date.isoformat(),
            "recipient": "space-recipient",
            "currency": "KZT",
            "sender": "Payer",
        }
        claim = BudgetBridge(self.budget, BudgetTurn(1, "resident-pdf", True), evidence, "file")
        received = BudgetBridge(self.budget, BudgetTurn(2, "accountant-pdf"), evidence, "file")
        first = asyncio.run(claim.execute(Call("record_claim", {}, "claim")))
        second = asyncio.run(received.execute(Call("record_known_receipt", {}, "received")))
        self.assertEqual(Outcome.OK, first.outcome)
        self.assertEqual(Outcome.OK, second.outcome)
        self.assertEqual(first.data["case_id"], second.data["case_id"])
        (saved,) = self.store.snapshot()
        self.assertEqual(25_000, saved.payment.cash_amount)

    def test_select_payment_is_accountant_only_and_binds_without_confirming(self) -> None:
        claim = self.budget.record_assertion(
            BudgetTurn(1, "claim-for-selection", True),
            ReceiptEvidence(25_000, self.payment_date, "space-recipient"),
        )
        select = Call("select_payment", {"payment_id": claim.payment.id}, "select")
        resident = BudgetBridge(self.budget, BudgetTurn(1, "self-select", True))
        accountant = BudgetBridge(self.budget, BudgetTurn(2, "accountant-select"))
        self.assertEqual(Outcome.FORBIDDEN, asyncio.run(resident.execute(select)).outcome)
        result = asyncio.run(accountant.execute(select))
        self.assertEqual(Outcome.OK, result.outcome)
        self.assertEqual(claim.payment.id, accountant.payment_id)
        self.assertEqual(ReceiptStatus.CLAIMED, result.data["status"])
        self.assertEqual([], result.data["factual_contributions"])
        confirmed = asyncio.run(
            accountant.execute(
                Call(
                    "confirm_receipt",
                    {"amount": 25_000, "received_on": self.payment_date.isoformat()},
                    "confirm",
                )
            )
        )
        self.assertEqual(ReceiptStatus.CONFIRMED, confirmed.data["status"])

    def test_future_transfer_is_a_clarification_without_a_payment(self) -> None:
        bridge = BudgetBridge(
            self.budget, BudgetTurn(1, "future", True, local_date=date(2026, 12, 1))
        )
        result = asyncio.run(
            bridge.execute(
                Call(
                    "record_claim",
                    {"amount": 25_000, "paid_on": "2026-12-02", "recipient": "space-recipient"},
                    "claim",
                )
            )
        )
        self.assertEqual(Outcome.CLARIFY, result.outcome)
        self.assertEqual((), self.store.snapshot())

    def test_model_arguments_cannot_replace_extracted_recipient_or_currency(self) -> None:
        args: dict[str, Json] = {
            "amount": 25_000,
            "paid_on": self.payment_date.isoformat(),
            "recipient": "space-recipient",
            "currency": "KZT",
        }
        call = Call("record_claim", args, "claim")
        evidence: dict[str, Json] = {
            "amount": "25000",
            "date": self.payment_date.isoformat(),
            "recipient": "another-recipient",
            "currency": "KZT",
        }
        turn = BudgetTurn(1, "attachment", True)
        for attachment in (
            evidence,
            {**evidence, "recipient": None},
            {**evidence, "recipient": "space-recipient", "currency": "USD"},
        ):
            result = asyncio.run(BudgetBridge(self.budget, turn, attachment).execute(call))
            self.assertEqual(Outcome.CLARIFY, result.outcome)
        mismatch = {**evidence, "recipient": "space-recipient", "recipient_account": "+77009999999"}
        result = asyncio.run(BudgetBridge(self.budget, turn, mismatch).execute(call))
        self.assertEqual(Outcome.CLARIFY, result.outcome)
        self.assertIn("Вы уверены, что это правильная квитанция?", str(result.data["question"]))
        self.assertEqual((), self.store.snapshot())
        valid = {
            **evidence,
            "recipient_account": "8 (700) 123-45-67",
            "amount": "26000",
        }
        result = asyncio.run(BudgetBridge(self.budget, turn, valid).execute(call))
        self.assertEqual(Outcome.OK, result.outcome)
        self.assertEqual(26_000, result.data["claimed_amount"])

    def test_three_month_prepayment_projects_one_receipt_and_three_periods(self) -> None:
        months = (date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1))
        claim = self.budget.record_assertion(
            BudgetTurn(1, "prepayment", True),
            ReceiptEvidence(60_000, self.payment_date, "space-recipient", payer_label="Resident"),
        ).payment
        resident = BudgetTurn(1, "periods", True, claim.id)
        accountant = BudgetTurn(2, "confirm", payment_id=claim.id)
        proposed = self.budget.record_allocation(
            resident,
            tuple(AllocationLine(Purpose.CONTRIBUTION, 20_000, month) for month in months),
        ).payment
        self.assertEqual(0, proposed.cash_amount)
        self.budget.record_allocation(accountant, proposed.candidate)
        self.budget.record_receipt_decision(
            accountant,
            ReceiptStatus.CONFIRMED,
            received_amount=60_000,
            received_on=self.payment_date,
        )

        report = project_incoming(
            self.store.snapshot(),
            counterparties={},
            period_labels=dict(zip(months, ("22Декабрь", "23Январь", "24Февраль"), strict=True)),
        )
        self.assertEqual(60_000, report.net_cash_movement)
        self.assertEqual(1, len(self.store.snapshot()))
        self.assertEqual(months, tuple(row.target_month for row in report.factual_rows))
        self.assertEqual(
            {(month, Purpose.CONTRIBUTION): 20_000 for month in months},
            report.period_totals(),
        )
        self.assertTrue(all(row.paid_on == self.payment_date for row in report.factual_rows))
        self.assertTrue(all(row.cells()[1] == "Участник спейса" for row in report.factual_rows))

    def test_guest_donation_uses_telegram_name_instead_of_receipt_name(self) -> None:
        guest = BudgetTurn(8, "guest", actor_label="Telegram name")
        claim = self.budget.record_assertion(
            guest,
            ReceiptEvidence(8_000, self.payment_date, "space-recipient", payer_label="Guest donor"),
        ).payment
        donor_reply = BudgetTurn(8, "donation-purpose", payment_id=claim.id)
        self.budget.record_allocation(
            donor_reply, (AllocationLine(Purpose.DONATION, 8_000, comment="Flood cleanup"),)
        )
        accountant = BudgetTurn(2, "confirm-guest", payment_id=claim.id)
        month = date(2026, 12, 1)
        line = self.budget.read_case(accountant).payment.candidate[0]
        self.assertIsNone(line.resident_id)
        self.budget.record_allocation(
            accountant, (AllocationLine(line.purpose, line.amount, month, comment=line.comment),)
        )
        self.budget.record_receipt_decision(
            accountant,
            ReceiptStatus.CONFIRMED,
            received_amount=8_000,
            received_on=self.payment_date,
        )

        report = project_incoming(
            self.store.snapshot(), counterparties={}, period_labels={month: "22Декабрь"}
        )
        (row,) = report.factual_rows
        self.assertEqual("Telegram name", row.cells()[1])
        self.assertEqual("Flood cleanup", row.comment)
        self.assertEqual({(month, Purpose.DONATION): 8_000}, report.period_totals())
        self.assertEqual(8_000, report.net_cash_movement)

    def test_identical_attachment_without_bank_reference_reuses_payment(self) -> None:
        evidence = ReceiptEvidence(25_000, self.payment_date, "space-recipient")
        first = self.budget.record_assertion(
            BudgetTurn(1, "pdf-first", True), evidence, fingerprint="same-bytes"
        )
        second = self.budget.record_assertion(
            BudgetTurn(1, "pdf-again", True), evidence, fingerprint="same-bytes"
        )
        distinct = self.budget.record_assertion(
            BudgetTurn(1, "pdf-other", True), evidence, fingerprint="different-bytes"
        )
        self.assertEqual(first.payment.id, second.payment.id)
        self.assertNotEqual(first.payment.id, distinct.payment.id)
        self.assertEqual(2, len(SqliteBudgetStore(self.path).snapshot()))

    def test_explicit_own_contribution_survives_missing_membership_lookup(self) -> None:
        claim = self.budget.record_assertion(
            BudgetTurn(1, "submitted-receipt"),
            ReceiptEvidence(40_000, self.payment_date, "space-recipient"),
        )
        payment_id = claim.payment.id
        accountant = BudgetTurn(2, "accountant-button", payment_id=payment_id)
        submitter = BudgetTurn(1, "my-contribution", payment_id=payment_id, is_resident=False)
        line = AllocationLine(Purpose.CONTRIBUTION, 40_000, date(2026, 12, 1))
        ambiguous = self.budget.record_allocation(submitter, (line,))
        self.assertFalse(ambiguous.payment.candidate[0].complete)
        with self.assertRaises(ValueError):
            self.budget.record_allocation(
                accountant, (AllocationLine(Purpose.CONTRIBUTION, 40_000, line.period, "self"),)
            )

        bridge = BudgetBridge(self.budget, submitter)
        proposal = asyncio.run(
            bridge.execute(
                Call(
                    "record_allocation",
                    {
                        "lines": [
                            {
                                "purpose": "contribution",
                                "amount": 40_000,
                                "period": "2026-12-01",
                                "resident_id": "self",
                            }
                        ]
                    },
                    "own-contribution",
                )
            )
        )
        self.assertEqual(Outcome.OK, proposal.outcome)
        saved = self.store.get(payment_id)
        self.assertEqual("1", saved.payment.candidate[0].resident_id)
        self.assertEqual((), saved.payment.factual_lines)
        updated = self.budget.decide_from_plan_card(
            accountant, received=True, version=saved.confirmation_version()
        )
        self.assertEqual("1", updated.payment.factual_lines[0].resident_id)

    def test_contribution_resolves_explicit_resident_username_to_stable_id(self) -> None:
        self.store.observe_telegram_identity(8, "OriginalNick", resident=True)
        claim = self.budget.record_assertion(
            BudgetTurn(1, "payer", True, actor_label="@payer"),
            ReceiptEvidence(25_000, self.payment_date, "space-recipient"),
        )
        line = AllocationLine(
            Purpose.CONTRIBUTION, 25_000, date(2026, 12, 1), resident_id="@originalnick"
        )
        proposed = self.budget.record_allocation(
            BudgetTurn(1, "for-resident", True, claim.payment.id), (line,)
        )
        self.store.observe_telegram_identity(8, "NewNick", resident=True)
        self.assertIsNone(self.store.resident_by_username("OriginalNick"))
        self.assertEqual(8, self.store.resident_by_username("NewNick"))
        self.assertEqual("@payer", proposed.submitter_label)
        self.assertEqual("8", proposed.payment.candidate[0].resident_id)

    def test_allocation_replacement_keeps_cash_and_records_predecessor(self) -> None:
        claim = self.budget.record_assertion(
            BudgetTurn(1, "receipt", True),
            ReceiptEvidence(25_000, self.payment_date, "space-recipient"),
        ).payment
        accountant = BudgetTurn(2, "confirm", payment_id=claim.id)
        december = date(2026, 12, 1)
        january = date(2027, 1, 1)
        self.budget.record_allocation(
            accountant, (AllocationLine(Purpose.CONTRIBUTION, 25_000, december, "1"),)
        )
        self.budget.record_receipt_decision(
            accountant,
            ReceiptStatus.CONFIRMED,
            received_amount=25_000,
            received_on=self.payment_date,
        )
        correction = BudgetTurn(2, "correction", payment_id=claim.id)
        replacement = (AllocationLine(Purpose.CONTRIBUTION, 25_000, january, "1"),)
        for _ in range(2):
            payment = self.budget.record_allocation(
                correction, replacement, reason="Corrected target month"
            ).payment
            self.assertEqual(25_000, payment.cash_amount)
            self.assertEqual(replacement, payment.factual_lines)
        with closing(sqlite3.connect(self.path)) as database:
            rows = database.execute(
                "SELECT actor_id, source_ref, reason, previous_lines, replacement_lines "
                "FROM budget_allocation_edit WHERE payment_id = ?",
                (claim.id,),
            ).fetchall()
        ((actor, source, reason, previous, current),) = rows
        self.assertEqual((2, "correction", "Corrected target month"), (actor, source, reason))
        self.assertEqual(december.isoformat(), json.loads(previous)[0]["period"])
        self.assertEqual(january.isoformat(), json.loads(current)[0]["period"])
