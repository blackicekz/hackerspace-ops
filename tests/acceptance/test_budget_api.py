import asyncio
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from hackerspace_agent.budget_loop import BudgetLoop, Call, Json, Outcome, Reply, Request
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS, BudgetBridge
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import (
    AdminNotification,
    Budget,
    BudgetRoles,
    BudgetTurn,
    DirectSpaceReceipt,
    ExpenseSourceConflict,
    InabilityReason,
    ReceiptEvidence,
    RecipientMismatch,
    RecipientUnknown,
)
from hackerspace_backend.application.budget_reports import project_incoming
from hackerspace_backend.domain.budget_expense import ExpensePurpose
from hackerspace_backend.domain.budget_payment import AllocationLine, Purpose, ReceiptStatus
from hackerspace_backend.domain.budget_refund import ContributionSource, RefundLine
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
            denied = await guest.execute(
                Call(
                    "confirm_receipt",
                    {"amount": 25_000, "received_on": "2026-12-02", "actor_id": 2},
                    "model-confirm",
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

    def test_direct_attachment_routing_survives_invalid_bridge_arguments(self) -> None:
        accepted_facts: dict[str, Json] = {"recipient": "space-recipient"}
        fingerprint = "direct-attachment-with-invalid-tool-period"
        first = BudgetBridge(
            self.budget, BudgetTurn(1, "recognised-first", True), accepted_facts, fingerprint
        )
        arguments: dict[str, Json] = {
            "intermediary_id": 8,
            "asset": "KZT",
            "reported_amount": "50000",
        }
        invalid = Call(
            "record_intermediary_transfer", {**arguments, "period": "2026-12"}, "invalid"
        )
        rejected = asyncio.run(first.execute(invalid))
        self.assertEqual(Outcome.CLARIFY, rejected.outcome)
        self.assertIn("2026-12", str(rejected.data["detail"]))
        duplicate = BudgetBridge(
            self.budget,
            BudgetTurn(9, "unrecognised-copy", True),
            {"status": "unavailable"},
            fingerprint,
        )
        retry = asyncio.run(
            duplicate.execute(Call("record_intermediary_transfer", arguments, "retry"))
        )
        self.assertEqual(Outcome.CLARIFY, retry.outcome)
        self.assertEqual("direct_space_receipt", retry.data["reason"])
        self.assertEqual((), self.store.snapshot())
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                [], connection.execute("SELECT id FROM budget_intermediary").fetchall()
            )

    def test_trusted_recipient_without_fingerprint_blocks_only_the_same_source(self) -> None:
        source = BudgetTurn(1, "direct-recipient-no-fingerprint", True)
        bridge = BudgetBridge(self.budget, source, {"recipient": "space-recipient"})
        self.assertEqual("space", asyncio.run(bridge.read_context())["receipt_destination"])
        args: dict[str, Json] = {"intermediary_id": 8, "asset": "KZT", "reported_amount": "50000"}
        invalid = Call("record_intermediary_transfer", {**args, "period": "2026-12"}, "invalid")
        self.assertEqual(Outcome.CLARIFY, asyncio.run(bridge.execute(invalid)).outcome)
        retry = asyncio.run(
            BudgetBridge(self.budget, source).execute(
                Call("record_intermediary_transfer", args, "retry")
            )
        )
        self.assertEqual(Outcome.CLARIFY, retry.outcome)
        self.assertEqual("direct_space_receipt", retry.data["reason"])
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                source,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
        unrelated = self.budget.record_intermediary(
            BudgetTurn(1, "independent-route", True),
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
        )
        self.assertEqual("independent-route", unrelated.source_ref)
        self.assertEqual((), self.store.snapshot())

    def test_backend_owns_direct_receipt_routing_for_intermediary_reports(self) -> None:
        turn = BudgetTurn(1, "direct-backend", is_resident=True)
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                turn,
                intermediary_id=2,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_recipient_ref="8 (700) 123-45-67",
            )
        accepted = self.budget.record_intermediary(
            BudgetTurn(1, "separate-intermediary-message", True),
            intermediary_id=2,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_recipient_ref="intermediary-account",
        )
        self.assertEqual(2, accepted.intermediary_id)
        self.assertEqual((), self.store.snapshot())

    def test_saved_direct_receipt_blocks_intermediary_without_attachment_facts(self) -> None:
        turn = BudgetTurn(1, "recorded-direct-source", is_resident=True)
        claim = self.budget.record_assertion(
            turn, ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                turn, intermediary_id=2, asset="KZT", reported_amount="50000", period=None
            )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                turn,
                intermediary_id=2,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_recipient_ref="intermediary-account",
            )
        self.assertEqual((claim,), self.store.snapshot())
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                [], connection.execute("SELECT id FROM budget_intermediary").fetchall()
            )

    def test_observing_known_direct_file_marks_opaque_source_without_creating_a_claim(self) -> None:
        evidence = ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        saved = self.budget.record_assertion(
            BudgetTurn(1, "first", True), evidence, fingerprint="known-file"
        )
        for recipient, fingerprint in (
            (None, "known-file"),
            ("intermediary", "known-file"),
            (None, "unknown-file"),
        ):
            with self.subTest(recipient=recipient, fingerprint=fingerprint):
                turn = BudgetTurn(9, f"copy:{recipient}:{fingerprint}", True)
                self.budget.observe_direct_attachment(turn, recipient, fingerprint)

                def route(source: BudgetTurn) -> str:
                    return self.budget.record_intermediary(
                        source,
                        intermediary_id=8,
                        asset="KZT",
                        reported_amount="50000",
                        period=None,
                    ).source_ref

                if fingerprint == "known-file":
                    with self.assertRaises(DirectSpaceReceipt):
                        route(turn)
                else:
                    self.assertEqual(turn.source_ref, route(turn))
        self.assertEqual((saved,), self.store.snapshot())

    def test_bound_direct_payment_blocks_route_but_bound_cash_does_not(self) -> None:
        direct = self.budget.record_assertion(
            BudgetTurn(1, "bank", True),
            ReceiptEvidence(50_000, self.payment_date, "space-recipient"),
        )
        cash = self.budget.record_cash_claim(
            BudgetTurn(1, "cash", True, local_date=self.payment_date), amount=5_000
        )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(1, "bank-reply", True, payment_id=direct.payment.id),
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(1, "bank-reply", True),
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
        route = self.budget.record_intermediary(
            BudgetTurn(1, "cash-reply", True, payment_id=cash.payment.id),
            intermediary_id=8,
            asset="KZT",
            reported_amount="5000",
            period=None,
        )
        self.assertEqual("cash-reply", route.source_ref)
        self.assertEqual((direct, cash), self.store.snapshot())

    def test_saved_direct_receipt_fingerprint_blocks_and_retires_an_intermediary_source(
        self,
    ) -> None:
        forwarded = BudgetTurn(1, "forwarded-file", True)
        unknown = self.budget.record_intermediary(
            forwarded,
            intermediary_id=2,
            asset="KZT",
            reported_amount="50000",
            period=None,
        )
        saved = self.budget.record_assertion(
            BudgetTurn(1, "first-file", True),
            ReceiptEvidence(50_000, self.payment_date, "space-recipient"),
            fingerprint="trusted-synthetic-fingerprint",
        )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                forwarded,
                intermediary_id=2,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint="trusted-synthetic-fingerprint",
            )
        with self.assertRaises(KeyError):
            self.store.get_intermediary(unknown.id)
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                forwarded,
                intermediary_id=2,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
        self.assertEqual((saved,), self.store.snapshot())
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(
                [], connection.execute("SELECT id FROM budget_intermediary").fetchall()
            )

    def test_recognized_recipient_blocks_route_retries_before_a_claim_is_saved(self) -> None:
        turn = BudgetTurn(1, "opaque-original-message", True)
        route = self.budget.record_intermediary(
            turn,
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
        )
        fingerprint = "recognized-synthetic-space-file"
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                turn,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_recipient_ref="space-recipient",
                receipt_fingerprint=fingerprint,
            )
        with self.assertRaises(KeyError):
            self.store.get_intermediary(route.id)
        for source, attachment in [
            (turn, None),
            (BudgetTurn(1, "opaque-forward", True), fingerprint),
        ]:
            with self.subTest(source=source.source_ref), self.assertRaises(DirectSpaceReceipt):
                self.budget.record_intermediary(
                    source,
                    intermediary_id=8,
                    asset="KZT",
                    reported_amount="50000",
                    period=None,
                    receipt_fingerprint=attachment,
                )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                turn,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint="unrelated-file",
            )
        accepted = self.budget.record_intermediary(
            BudgetTurn(1, "different-transfer", True),
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_fingerprint="unrelated-file",
        )
        self.assertEqual("different-transfer", accepted.source_ref)
        self.assertEqual((), self.store.snapshot())

    def test_recognized_direct_file_preserves_foreign_route_but_prevents_new_link(self) -> None:
        fingerprint = "file-reported-by-different-resident"
        foreign = BudgetTurn(1, "opaque-original-message", True)
        route = self.budget.record_intermediary(
            foreign,
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_fingerprint=fingerprint,
        )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(9, "recognized-copy", True),
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_recipient_ref="space-recipient",
                receipt_fingerprint=fingerprint,
            )
        self.assertEqual(route, self.store.get_intermediary(route.id))
        with self.assertRaisesRegex(ValueError, "manual reconciliation"):
            self.budget.record_assertion(
                BudgetTurn(8, "unrelated-onward", True),
                ReceiptEvidence(50_000, self.payment_date, "space-recipient"),
                route_id=route.id,
            )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                foreign,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
        self.assertEqual((), self.store.snapshot())

    def test_forbidden_receipt_actions_still_retain_trusted_file_routing_evidence(self) -> None:
        route = self.budget.record_intermediary(
            BudgetTurn(1, "unrelated-intermediary-report", True),
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
        )
        evidence = ReceiptEvidence(
            50_000, self.payment_date, "space-recipient", payer_label="Synthetic Payer"
        )
        actor = BudgetTurn(9, "recognised-direct-file", True)
        for tool in ("link", "confirm", "intermediary"):
            with self.subTest(tool=tool):
                fingerprint = f"synthetic-file-{tool}"
                with self.assertRaises(PermissionError):
                    if tool == "link":
                        self.budget.record_assertion(
                            actor, evidence, route_id=route.id, fingerprint=fingerprint
                        )
                    elif tool == "confirm":
                        self.budget.record_known_receipt(actor, evidence, fingerprint=fingerprint)
                    else:
                        self.budget.record_intermediary(
                            BudgetTurn(9, "nonresident-attempt", False),
                            intermediary_id=8,
                            asset="KZT",
                            reported_amount="50000",
                            period=None,
                            receipt_recipient_ref="space-recipient",
                            receipt_fingerprint=fingerprint,
                        )
                with self.assertRaises(DirectSpaceReceipt):
                    self.budget.record_intermediary(
                        BudgetTurn(1, f"opaque-reupload-{tool}", True),
                        intermediary_id=8,
                        asset="KZT",
                        reported_amount="50000",
                        period=None,
                        receipt_fingerprint=fingerprint,
                    )
                self.assertEqual((), self.store.snapshot())
                self.assertEqual(route, self.store.get_intermediary(route.id))
        # Verified routing facts about other files did not grant or revoke onward-link permission.
        accepted = self.budget.record_assertion(
            BudgetTurn(8, "genuine-onward-receipt", True),
            evidence,
            route_id=route.id,
        )
        self.assertEqual((accepted,), self.store.snapshot())

    def test_conflicting_direct_claim_retains_routing_evidence_without_saving_payment(self) -> None:
        fingerprint = "direct-file-previously-opaque"
        route = self.budget.record_intermediary(
            BudgetTurn(1, "opaque-original-message", True),
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_fingerprint=fingerprint,
        )
        evidence = ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        with self.assertRaisesRegex(ValueError, "manual reconciliation"):
            self.budget.record_assertion(
                BudgetTurn(9, "recognized-copy", True),
                evidence,
                fingerprint=fingerprint,
            )
        self.assertEqual((), self.store.snapshot())
        self.assertEqual(route, self.store.get_intermediary(route.id))
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(9, "opaque-reupload", True),
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint=fingerprint,
            )
        with self.assertRaisesRegex(ValueError, "manual reconciliation"):
            self.budget.record_assertion(
                BudgetTurn(8, "unrelated-onward", True),
                evidence,
                route_id=route.id,
            )
        self.assertEqual((), self.store.snapshot())
        self.assertEqual(route, self.store.get_intermediary(route.id))

    def test_conflicting_known_receipt_retains_routing_evidence_but_rolls_back_confirmation(
        self,
    ) -> None:
        evidence = ReceiptEvidence(
            50_000,
            self.payment_date,
            "space-recipient",
            "test-bank-ref",
            "Synthetic Payer",
        )
        claim = self.budget.record_assertion(BudgetTurn(9, "claim-before-file", True), evidence)
        fingerprint = "direct-file-previously-opaque"
        route = self.budget.record_intermediary(
            BudgetTurn(1, "opaque-original-message", True),
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_fingerprint=fingerprint,
        )
        with self.assertRaisesRegex(ValueError, "manual reconciliation"):
            self.budget.record_known_receipt(
                BudgetTurn(2, "recognized-copy", True),
                evidence,
                fingerprint=fingerprint,
            )
        self.assertEqual(
            ReceiptStatus.CLAIMED, self.store.get(claim.payment.id).payment.decision.status
        )
        self.assertEqual((claim,), self.store.snapshot())
        self.assertEqual(route, self.store.get_intermediary(route.id))
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(9, "opaque-reupload", True),
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint=fingerprint,
            )

    def test_unrelated_submitter_cannot_route_a_matched_bank_receipt_after_manual_review(
        self,
    ) -> None:
        evidence = ReceiptEvidence(50_000, self.payment_date, "space-recipient", "test-bank-ref")
        claim = self.budget.record_assertion(BudgetTurn(1, "original-claim", True), evidence)
        fingerprint = "matching-receipt-from-another-submitter"
        with self.assertRaisesRegex(ValueError, "transaction requires manual reconciliation"):
            self.budget.record_assertion(
                BudgetTurn(9, "recognized-copy", True),
                evidence,
                fingerprint=fingerprint,
            )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(9, "opaque-reupload", True),
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint=fingerprint,
            )
        self.assertEqual((claim,), self.store.snapshot())

    def test_not_received_stays_final_but_matched_receipt_file_cannot_be_routed(self) -> None:
        evidence = ReceiptEvidence(
            50_000,
            self.payment_date,
            "space-recipient",
            "test-bank-ref",
            "Synthetic Payer",
        )
        claim = self.budget.record_assertion(BudgetTurn(1, "claim-before-file", True), evidence)
        saved = self.budget.record_receipt_decision(
            BudgetTurn(2, "not-received", payment_id=claim.payment.id),
            ReceiptStatus.NOT_RECEIVED,
        )
        fingerprint = "late-synthetic-direct-file"
        with self.assertRaisesRegex(ValueError, "changing a final receipt decision"):
            self.budget.record_known_receipt(
                BudgetTurn(2, "recognized-copy", True),
                evidence,
                fingerprint=fingerprint,
            )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(1, "opaque-reupload", True),
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint=fingerprint,
            )
        self.assertEqual((saved,), self.store.snapshot())
        self.assertEqual(ReceiptStatus.NOT_RECEIVED, saved.payment.decision.status)
        self.assertEqual(0, saved.payment.cash_amount)

    def test_recognized_recipient_also_reconciles_a_stored_direct_fingerprint(self) -> None:
        provisional_source = BudgetTurn(1, "file-not-downloaded", True)
        route = self.budget.record_intermediary(
            provisional_source,
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
        )
        fingerprint = "same-synthetic-file"
        saved = self.budget.record_assertion(
            BudgetTurn(1, "saved-direct-file", True),
            ReceiptEvidence(50_000, self.payment_date, "space-recipient"),
            fingerprint=fingerprint,
        )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                provisional_source,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_recipient_ref="space-recipient",
                receipt_fingerprint=fingerprint,
            )
        with self.assertRaises(KeyError):
            self.store.get_intermediary(route.id)
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                provisional_source,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
        self.assertEqual((saved,), self.store.snapshot())

    def test_source_replay_binds_direct_fingerprint_before_intermediary_retry(self) -> None:
        direct = BudgetTurn(1, "direct-before-file", True)
        opaque = BudgetTurn(1, "unknown-file", True)
        evidence = ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        saved = self.budget.record_assertion(direct, evidence)
        fingerprint = "shared-synthetic-bytes"
        route = self.budget.record_intermediary(
            opaque,
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_fingerprint=fingerprint,
        )
        self.assertEqual(
            saved,
            self.budget.record_assertion(direct, evidence, fingerprint=fingerprint),
        )
        with self.assertRaises(KeyError):
            self.store.get_intermediary(route.id)
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                opaque,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint=fingerprint,
            )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                opaque,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
        self.assertEqual((saved,), self.store.snapshot())

    def test_same_source_known_receipt_can_bind_a_file_without_confirming_the_claim(self) -> None:
        direct = BudgetTurn(2, "direct-before-file", True)
        opaque = BudgetTurn(2, "unknown-file", True)
        evidence = ReceiptEvidence(
            50_000, self.payment_date, "space-recipient", payer_label="Synthetic Payer"
        )
        saved = self.budget.record_assertion(direct, evidence)
        route = self.budget.record_intermediary(
            opaque,
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_fingerprint="same-synthetic-file",
        )
        replay = self.budget.record_known_receipt(
            direct, evidence, fingerprint="same-synthetic-file"
        )
        self.assertEqual(saved, replay)
        self.assertEqual(ReceiptStatus.CLAIMED, replay.payment.decision.status)
        with self.assertRaises(KeyError):
            self.store.get_intermediary(route.id)
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                opaque,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
        self.assertEqual((saved,), self.store.snapshot())

    def test_mismatched_source_replay_does_not_bind_unrelated_attachment(self) -> None:
        direct = BudgetTurn(1, "direct-before-file", True)
        opaque = BudgetTurn(1, "unknown-file", True)
        saved = self.budget.record_assertion(
            direct, ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        )
        fingerprint = "different-synthetic-bytes"
        route = self.budget.record_intermediary(
            opaque,
            intermediary_id=8,
            asset="KZT",
            reported_amount="25000",
            period=None,
            receipt_fingerprint=fingerprint,
        )
        self.assertEqual(
            saved,
            self.budget.record_assertion(
                direct,
                ReceiptEvidence(25_000, self.payment_date, "space-recipient"),
                fingerprint=fingerprint,
            ),
        )
        self.assertEqual(route, self.store.get_intermediary(route.id))
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(1, "different-file-forward", True),
                intermediary_id=8,
                asset="KZT",
                reported_amount="25000",
                period=None,
                receipt_fingerprint=fingerprint,
            )
        self.assertEqual((saved,), self.store.snapshot())
        separate = self.budget.record_assertion(
            BudgetTurn(1, "correct-source-for-other-receipt", True),
            ReceiptEvidence(25_000, self.payment_date, "space-recipient"),
            fingerprint=fingerprint,
        )
        self.assertNotEqual(saved.payment.id, separate.payment.id)

    def test_direct_file_with_conflicting_bank_evidence_is_not_bound_or_routable(self) -> None:
        saved = self.budget.record_assertion(
            BudgetTurn(1, "first-claim", True),
            ReceiptEvidence(50_000, self.payment_date, "space-recipient", "reference"),
        )
        fingerprint = "direct-file-with-different-amount"
        with self.assertRaisesRegex(ValueError, "transaction requires manual reconciliation"):
            self.budget.record_assertion(
                BudgetTurn(1, "conflicting-bank-details", True),
                ReceiptEvidence(25_000, self.payment_date, "space-recipient", "reference"),
                fingerprint=fingerprint,
            )
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                BudgetTurn(9, "opaque-reupload", True),
                intermediary_id=8,
                asset="KZT",
                reported_amount="25000",
                period=None,
                receipt_fingerprint=fingerprint,
            )
        self.assertEqual((saved,), self.store.snapshot())

    def test_source_replay_cannot_reassign_a_fingerprint_from_another_receipt(self) -> None:
        first = BudgetTurn(1, "direct-before-file", True)
        second = BudgetTurn(1, "other-direct-file", True)
        evidence = ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        saved = self.budget.record_assertion(first, evidence)
        other = self.budget.record_assertion(second, evidence, fingerprint="other-payment-file")
        self.assertNotEqual(saved.payment.id, other.payment.id)
        with self.assertRaisesRegex(ValueError, "receipt identifiers point to different payments"):
            self.budget.record_assertion(first, evidence, fingerprint="other-payment-file")
        self.assertEqual(
            other,
            self.budget.record_assertion(
                BudgetTurn(1, "copied-other-file", True), evidence, fingerprint="other-payment-file"
            ),
        )
        self.assertEqual(saved, self.store.get(saved.payment.id))

    def test_intermediary_replay_records_only_first_available_fingerprint(self) -> None:
        turn = BudgetTurn(1, "initial-route", True)

        def replay(file: str | None = None) -> str:
            return self.budget.record_intermediary(
                turn,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint=file,
            ).id

        route_id = replay()
        self.assertEqual(route_id, replay("first-file"))
        self.assertEqual(route_id, replay("later-file"))
        evidence = ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        self.budget.record_assertion(
            BudgetTurn(1, "later-copy", True), evidence, fingerprint="later-file"
        )
        self.assertEqual(route_id, self.store.get_intermediary(route_id).id)
        self.budget.record_assertion(
            BudgetTurn(1, "first-copy", True), evidence, fingerprint="first-file"
        )
        with self.assertRaises(KeyError):
            self.store.get_intermediary(route_id)

    def test_recognized_file_replaces_an_unlinked_route_from_a_different_source(self) -> None:
        fingerprint = "synthetic-shared-file"
        unknown = self.budget.record_intermediary(
            BudgetTurn(1, "opaque-first-file", True),
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_fingerprint=fingerprint,
        )
        saved = self.budget.record_assertion(
            BudgetTurn(1, "recognized-forward", True),
            ReceiptEvidence(50_000, self.payment_date, "space-recipient"),
            fingerprint=fingerprint,
        )
        with self.assertRaises(KeyError):
            self.store.get_intermediary(unknown.id)
        with self.assertRaises(KeyError):
            self.budget.record_assertion(
                BudgetTurn(8, "unrelated-onward-file", True),
                ReceiptEvidence(25_000, self.payment_date, "space-recipient", "unrelated-bank"),
                route_id=unknown.id,
            )
        self.assertEqual((saved,), self.store.snapshot())

    def test_recognized_file_does_not_remove_a_linked_route_at_a_different_source(self) -> None:
        fingerprint = "synthetic-linked-file"
        route = self.budget.record_intermediary(
            BudgetTurn(1, "opaque-linked-file", True),
            intermediary_id=8,
            asset="KZT",
            reported_amount="50000",
            period=None,
            receipt_fingerprint=fingerprint,
        )
        linked = self.budget.record_assertion(
            BudgetTurn(8, "valid-onward-file", True),
            ReceiptEvidence(50_000, self.payment_date, "space-recipient", "onward-bank"),
            route_id=route.id,
            fingerprint="separate-file",
        )
        with self.assertRaisesRegex(ValueError, "manual reconciliation"):
            self.budget.record_assertion(
                BudgetTurn(1, "recognized-linked-forward", True),
                ReceiptEvidence(50_000, self.payment_date, "space-recipient", "another-bank"),
                fingerprint=fingerprint,
            )
        self.assertEqual(route, self.store.get_intermediary(route.id))
        self.assertEqual((linked,), self.store.snapshot())

    def test_direct_receipt_replaces_earlier_unlinked_route_for_the_same_source(self) -> None:
        turn = BudgetTurn(1, "reclassified-source", is_resident=True)
        provisional = self.budget.record_intermediary(
            turn, intermediary_id=2, asset="KZT", reported_amount="50000", period=None
        )
        with self.assertRaises(RecipientMismatch):
            self.budget.record_assertion(
                turn, ReceiptEvidence(50_000, self.payment_date, "not-the-space")
            )
        self.assertEqual(provisional, self.store.get_intermediary(provisional.id))
        actual = self.budget.record_assertion(
            turn, ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        )
        self.assertEqual((actual,), self.store.snapshot())
        self.assertEqual(50_000, actual.payment.plan_amount)
        with self.assertRaises(KeyError):
            self.store.get_intermediary(provisional.id)
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                turn, intermediary_id=2, asset="KZT", reported_amount="50000", period=None
            )

    def test_same_source_cash_replay_does_not_remove_an_unlinked_route(self) -> None:
        turn = BudgetTurn(1, "cash-and-route", is_resident=True, local_date=self.payment_date)
        cash = self.budget.record_cash_claim(turn, amount=50_000)
        route = self.budget.record_intermediary(
            turn, intermediary_id=2, asset="KZT", reported_amount="50000", period=None
        )
        reclassified = self.budget.record_assertion(
            turn, ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        )
        self.assertEqual(cash, reclassified)
        self.assertTrue(reclassified.evidence.cash_handover)
        self.assertEqual((cash,), self.store.snapshot())
        self.assertEqual(route, self.store.get_intermediary(route.id))

    def test_cash_replay_retains_direct_routing_without_binding_the_file_to_cash(self) -> None:
        turn = BudgetTurn(1, "cash-before-file", True, local_date=self.payment_date)
        cash = self.budget.record_cash_claim(turn, amount=40_000)
        bank = ReceiptEvidence(50_000, self.payment_date, "space-recipient")
        fingerprint = "direct-file-at-cash-source"
        self.assertEqual(cash, self.budget.record_assertion(turn, bank, fingerprint=fingerprint))
        forwarded = BudgetTurn(9, "another-residents-reupload", True)
        with self.assertRaises(DirectSpaceReceipt):
            self.budget.record_intermediary(
                forwarded,
                intermediary_id=8,
                asset="KZT",
                reported_amount="50000",
                period=None,
                receipt_fingerprint=fingerprint,
            )
        self.assertEqual((cash,), self.store.snapshot())
        distinct = self.budget.record_assertion(forwarded, bank, fingerprint=fingerprint)
        self.assertNotEqual(cash.payment.id, distinct.payment.id)
        self.assertEqual(bank, distinct.evidence)
        self.assertEqual(cash, self.store.get(cash.payment.id))

    def test_direct_receipt_does_not_replace_an_intermediary_with_an_onward_receipt(self) -> None:
        turn = BudgetTurn(1, "linked-route-source", is_resident=True)
        route = self.budget.record_intermediary(
            turn, intermediary_id=2, asset="KZT", reported_amount="50000", period=None
        )
        onward = self.budget.record_assertion(
            BudgetTurn(2, "separate-onward-source", is_resident=True),
            ReceiptEvidence(50_000, self.payment_date, "space-recipient", "onward"),
            route_id=route.id,
        )
        with self.assertRaisesRegex(ValueError, "manual reconciliation"):
            self.budget.record_assertion(
                turn, ReceiptEvidence(50_000, self.payment_date, "space-recipient", "other")
            )
        self.assertEqual((onward,), self.store.snapshot())
        self.assertEqual(route, self.store.get_intermediary(route.id))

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
        result = asyncio.run(
            BudgetBridge(self.budget, resident).execute(
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_username": "@intermediary",
                        "asset": "USDT",
                        "reported_amount": "50",
                        "period": month.isoformat(),
                    },
                    "first-leg",
                )
            )
        )
        self.assertEqual(Outcome.OK, result.outcome)
        route_id = str(result.data["route_id"])
        self.assertEqual((), self.store.snapshot())
        route = SqliteBudgetStore(self.path).get_intermediary(route_id)
        self.assertEqual(8, route.intermediary_id)

        intermediary = BudgetTurn(8, "space-leg", True)
        evidence = ReceiptEvidence(25_000, self.payment_date, "space-recipient", "actual-bank-id")
        with self.assertRaises(PermissionError):
            self.budget.record_assertion(resident, evidence, route_id=route.id)
        claim = self.budget.record_assertion(intermediary, evidence, route_id=route.id)
        self.assertEqual(0, claim.payment.cash_amount)
        self.assertEqual("1", claim.payment.candidate[0].resident_id)
        replay = self.budget.record_assertion(intermediary, evidence, route_id=route.id)
        self.assertEqual(claim, replay)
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
