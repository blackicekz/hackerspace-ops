from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal

from hackerspace_backend.application.budget import BudgetCase
from hackerspace_backend.domain.budget_dnd import DndCollection
from hackerspace_backend.domain.budget_expense import Expense, ExpensePurpose
from hackerspace_backend.domain.budget_payment import Purpose, ReceiptStatus
from hackerspace_backend.domain.budget_refund import AllocatedRefund, ContributionSource


@dataclass(frozen=True)
class IncomingJournalRow:
    case_id: str
    position: int
    paid_on: date
    counterparty: str
    amount: int
    target_month: date
    period_label: str
    purpose: Purpose
    status: Literal["План", "Факт"]
    comment: str

    def cells(self) -> tuple[str | int, ...]:
        return (
            self.paid_on.strftime("%d.%m.%Y"),
            self.counterparty,
            "Приход",
            self.amount,
            self.amount,
            self.period_label,
            "Взнос" if self.purpose is Purpose.CONTRIBUTION else "Донат",
            self.status,
            self.comment,
        )


@dataclass(frozen=True)
class ExpenseJournalRow:
    case_id: str
    position: int
    target_month: date
    purpose: ExpensePurpose
    amount: int
    paid_on: date
    article: str
    period_label: str
    comment: str
    status: Literal["Факт"] = "Факт"

    def cells(self) -> tuple[str | int, ...]:
        return (
            self.paid_on.strftime("%d.%m.%Y"),
            self.article,
            "Расход",
            self.amount,
            -self.amount,
            self.period_label,
            self.purpose.value,
            self.status,
            self.comment,
        )


@dataclass(frozen=True)
class DndJournalRow:
    case_id: str
    position: int
    paid_on: date
    player: str
    amount: int
    target_month: date
    period_label: str
    comment: str
    purpose: Literal["D&D"] = "D&D"
    status: Literal["Факт"] = "Факт"

    def cells(self) -> tuple[str | int, ...]:
        return (
            self.paid_on.strftime("%d.%m.%Y"),
            self.player,
            "Приход",
            self.amount,
            self.amount,
            self.period_label,
            self.purpose,
            self.status,
            self.comment,
        )


@dataclass(frozen=True)
class IncomingReport:
    claimed_amount: int
    confirmed_amount: int
    confirmed_unallocated: int
    planned_rows: tuple[IncomingJournalRow, ...]
    factual_rows: tuple[IncomingJournalRow | ExpenseJournalRow | DndJournalRow, ...]
    refunded_amount: int
    rejected_cases: frozenset[str] = frozenset()
    expense_amount: int = 0
    direct_dnd_amount: int = 0

    @property
    def net_cash_movement(self) -> int:
        return (
            self.confirmed_amount
            + self.direct_dnd_amount
            - self.refunded_amount
            - self.expense_amount
        )

    def period_totals(self) -> dict[tuple[date, Purpose], int]:
        totals: dict[tuple[date, Purpose], int] = {}
        for row in self.factual_rows:
            if not isinstance(row, IncomingJournalRow):
                continue
            key = row.target_month, row.purpose
            totals[key] = totals.get(key, 0) + row.amount
        return totals


def project_incoming(
    cases: Iterable[BudgetCase],
    *,
    counterparties: Mapping[str, str],
    period_labels: Mapping[date, str],
    resident_names: Mapping[str, str] | None = None,
    refunds: Iterable[AllocatedRefund] = (),
    include_plan: bool = True,
    expenses: Iterable[Expense] = (),
    dnd_collections: Iterable[DndCollection] = (),
) -> IncomingReport:
    """Build the incoming view from one consistent snapshot of budget cases."""
    planned_rows = []
    factual_rows = []
    claimed_amount = 0
    confirmed_amount = 0
    confirmed_unallocated = 0
    rejected_cases: set[str] = set()
    for case in cases:
        payment = case.payment
        if payment.decision.status is ReceiptStatus.NOT_RECEIVED:
            rejected_cases.add(payment.id)
        claimed_amount += payment.plan_amount
        confirmed_amount += payment.cash_amount
        factual = payment.factual_lines
        if not factual:
            confirmed_unallocated += payment.cash_amount
        lines = factual
        status: Literal["План", "Факт"] = "Факт"
        paid_on = payment.decision.received_on or case.evidence.paid_on
        if include_plan and payment.plan_amount:
            lines = payment.candidate or payment.agreed
            status = "План"

        for position, line in enumerate(lines):
            if line.period is None:
                continue
            supplied_label = counterparties.get(payment.id)
            submitter = case.submitter_label
            nickname = next(
                (label for label in (submitter, supplied_label) if label and label.startswith("@")),
                None,
            )
            counterparty = nickname or submitter or supplied_label or "Участник спейса"
            if (
                line.purpose is Purpose.CONTRIBUTION
                and line.resident_id
                and line.resident_id != str(case.submitted_by)
                and (line.resident_id.isdecimal() or line.resident_id.startswith("@"))
            ):
                names = resident_names or {}
                counterparty = names.get(line.resident_id) or (
                    line.resident_id if line.resident_id.startswith("@") else "Участник спейса"
                )
            row = IncomingJournalRow(
                payment.id,
                position,
                paid_on,
                counterparty,
                line.amount,
                line.period,
                period_labels[line.period],
                line.purpose,
                status,
                line.comment,
            )
            if status == "План":
                planned_rows.append(row)
            else:
                factual_rows.append(row)
    contribution_rows = {
        ContributionSource(row.case_id, row.position): row
        for row in factual_rows
        if row.purpose is Purpose.CONTRIBUTION
    }
    refunded_amount = 0
    for allocated in refunds:
        refund = allocated.refund
        refunded_amount += refund.amount
        if sum(line.amount for line in allocated.lines) != refund.amount or any(
            line.source not in contribution_rows for line in allocated.lines
        ):
            continue
        for position, refund_line in enumerate(allocated.lines):
            factual_rows.append(
                replace(
                    contribution_rows[refund_line.source],
                    case_id=refund.id,
                    position=position,
                    paid_on=refund.paid_on,
                    amount=-refund_line.amount,
                    comment="",
                )
            )
    expense_rows = tuple(
        ExpenseJournalRow(
            item.id,
            0,
            item.target_month,
            item.purpose,
            item.amount,
            item.paid_on,
            item.article,
            period_labels[item.target_month],
            item.comment,
        )
        for item in expenses
    )
    collections = tuple(dnd_collections)
    dnd_rows = tuple(
        DndJournalRow(
            collection.id,
            position,
            collection.paid_on,
            entry.player,
            entry.amount,
            collection.target_month,
            period_labels[collection.target_month],
            collection.master or "",
        )
        for collection in collections
        for position, entry in enumerate(collection.entries)
    )
    return IncomingReport(
        claimed_amount,
        confirmed_amount,
        confirmed_unallocated,
        tuple(planned_rows),
        (*factual_rows, *expense_rows, *dnd_rows),
        refunded_amount,
        frozenset(rejected_cases),
        sum(row.amount for row in expense_rows),
        sum(row.amount for row in dnd_rows if not row.comment),
    )
