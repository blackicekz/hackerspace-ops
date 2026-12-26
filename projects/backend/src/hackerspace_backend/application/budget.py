import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from hashlib import sha256
from typing import Protocol

from hackerspace_backend.application.budget_journal import JournalSnapshot, JournalView
from hackerspace_backend.application.journal_report import JournalReport, ReportQuery
from hackerspace_backend.application.ports import IdentifierGenerator
from hackerspace_backend.domain.budget_dnd import DndCollection, DndEntry
from hackerspace_backend.domain.budget_expense import Expense, ExpensePurpose
from hackerspace_backend.domain.budget_payment import (
    AllocationLine,
    Payment,
    Purpose,
    ReceiptDecision,
    ReceiptStatus,
)
from hackerspace_backend.domain.budget_refund import Refund, RefundLimit, RefundLine
from hackerspace_backend.domain.budget_tariff import TariffVersion


class ExpenseSourceConflict(ValueError):
    """The same source already identifies a different recorded expense."""


@dataclass(frozen=True)
class BudgetRoles:
    accountant_id: int
    administrator_id: int
    events_lead_id: int
    expense_recorder_id: int | None = None


@dataclass(frozen=True)
class BudgetTurn:
    """Context bound by the trusted ingress before exposing tools to the agent."""

    actor_id: int
    source_ref: str
    is_resident: bool = False
    payment_id: str | None = None
    local_date: date | None = None
    actor_label: str | None = None
    payment_is_hint: bool = False

    @property
    def bound_payment_id(self) -> str | None:
        """A pending-case suggestion is not evidence about this message's transfer."""
        return None if self.payment_is_hint else self.payment_id


@dataclass(frozen=True)
class ReceiptEvidence:
    amount: int
    paid_on: date
    recipient_ref: str | None
    transaction_ref: str | None = None
    payer_label: str | None = None
    currency: str = "KZT"
    cash_handover: bool = False

    def __post_init__(self) -> None:
        if self.currency != "KZT":
            raise ValueError("only KZT transfers to the space can be recorded")


@dataclass(frozen=True)
class BudgetCase:
    payment: Payment
    submitted_by: int
    evidence: ReceiptEvidence
    submitter_label: str | None = None

    def credits(self, actor_id: int) -> bool:
        lines = self.payment.agreed or self.payment.candidate
        return any(
            line.purpose is Purpose.CONTRIBUTION and line.resident_id == str(actor_id)
            for line in lines
        )

    def confirmation_version(self) -> str:
        payment = self.payment
        displayed = (
            payment.claimed_amount,
            self.evidence.paid_on,
            payment.candidate,
            payment.agreed,
        )
        return sha256(repr(displayed).encode()).hexdigest()[:24]


@dataclass(frozen=True)
class IntermediaryTransfer:
    id: str
    source_ref: str
    resident_id: int
    intermediary_id: int
    asset: str
    reported_amount: str
    period: date | None

    def __post_init__(self) -> None:
        if self.resident_id == self.intermediary_id:
            raise ValueError("identify a separate intermediary")
        if not self.asset.strip() or not self.reported_amount.strip():
            raise ValueError("specify the amount and asset sent to the intermediary")
        if self.period is not None and self.period.day != 1:
            raise ValueError("target period must be the first day of a month")


@dataclass(frozen=True)
class AllocationEditSource:
    actor_id: int
    source_ref: str
    reason: str | None = None


@dataclass(frozen=True)
class BatchReceiptResult:
    payment_id: str
    status: str
    cash_kzt: int = 0
    has_factual_rows: bool = False


class BudgetRepository(Protocol):
    def resident_by_username(self, username: str) -> int | None: ...

    def recent_claims(self, limit: int | None = 10) -> tuple[BudgetCase, ...]: ...

    def contribution_history(self, resident_id: str) -> dict[date, int]: ...

    def record_intermediary(
        self,
        transfer: IntermediaryTransfer,
        *,
        receipt_fingerprint: str | None = None,
        bound_payment_id: str | None = None,
    ) -> IntermediaryTransfer: ...

    def remember_direct_route(
        self,
        source_ref: str,
        resident_id: int,
        fingerprint: str | None,
        *,
        retire_provisional: bool = True,
    ) -> None: ...

    def remember_known_direct_source(
        self,
        source_ref: str,
        resident_id: int,
        fingerprint: str | None,
        bound_payment_id: str | None,
    ) -> None: ...

    def get_intermediary(self, transfer_id: str) -> IntermediaryTransfer: ...

    def record_claim(
        self, case: BudgetCase, *, route_id: str | None = None, fingerprint: str | None = None
    ) -> BudgetCase: ...

    def record_dnd_collection(self, collection: DndCollection) -> DndCollection: ...

    def record_expense(self, expense: Expense) -> Expense: ...

    def record_refund(self, refund: Refund) -> Refund: ...

    def set_refund_limit(self, limit: RefundLimit) -> None: ...

    def allocate_refund(self, refund_id: str, lines: tuple[RefundLine, ...]) -> None: ...

    def get(self, payment_id: str) -> BudgetCase: ...

    def update(
        self,
        payment_id: str,
        change: Callable[[BudgetCase], BudgetCase],
        *,
        allocation_edit: AllocationEditSource | None = None,
    ) -> BudgetCase: ...


class InabilityReason(StrEnum):
    FORBIDDEN = "forbidden"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"


@dataclass(frozen=True)
class AdminNotification:
    destination: int
    source_ref: str
    payment_id: str | None
    reason: InabilityReason


class BudgetNotifications(Protocol):
    def record_once(self, notification: AdminNotification) -> None: ...


class DirectSpaceReceipt(ValueError):
    """A receipt to a space recipient cannot be reported as an intermediary transfer."""


class RecipientUnknown(ValueError):
    pass


class RecipientMismatch(ValueError):
    pass


def _recipient_key(value: str) -> str:
    normalized = " ".join(value.split()).casefold().rstrip(".")
    if re.fullmatch(r"[+0-9() -]+", normalized):
        digits = re.sub(r"[^0-9]", "", normalized)
        if len(digits) == 11 and digits[0] in {"7", "8"}:
            return "+7" + digits[1:]
    return normalized


class Budget:
    def __init__(
        self,
        repository: BudgetRepository,
        identifiers: IdentifierGenerator,
        notifications: BudgetNotifications,
        roles: BudgetRoles,
        recipient_refs: frozenset[str],
        tariffs: tuple[TariffVersion, ...] = (),
        journal: JournalView | None = None,
    ) -> None:
        self._repository = repository
        self._identifiers = identifiers
        self._notifications = notifications
        self._roles = roles
        self._recipient_refs = frozenset(_recipient_key(ref) for ref in recipient_refs)
        self._journal = journal
        self._tariffs = {tariff.id: tariff for tariff in tariffs}
        if len(self._tariffs) != len(tariffs):
            raise ValueError("tariff IDs must be unique")

    def is_configured_recipient(self, recipient: str) -> bool:
        return _recipient_key(recipient) in self._recipient_refs

    def observe_direct_attachment(
        self, turn: BudgetTurn, recipient_ref: str | None, fingerprint: str | None
    ) -> None:
        if recipient_ref and self.is_configured_recipient(recipient_ref):
            self._repository.remember_direct_route(
                turn.source_ref, turn.actor_id, fingerprint, retire_provisional=False
            )
        elif fingerprint is not None or turn.bound_payment_id is not None:
            self._repository.remember_known_direct_source(
                turn.source_ref, turn.actor_id, fingerprint, turn.bound_payment_id
            )

    def record_intermediary(
        self,
        turn: BudgetTurn,
        *,
        intermediary_id: int | None = None,
        intermediary_username: str | None = None,
        asset: str,
        reported_amount: str,
        period: date | None,
        receipt_recipient_ref: str | None = None,
        receipt_fingerprint: str | None = None,
    ) -> IntermediaryTransfer:
        self.observe_direct_attachment(turn, receipt_recipient_ref, receipt_fingerprint)
        if not turn.is_resident:
            self._forbid(turn)
        if receipt_recipient_ref and self.is_configured_recipient(receipt_recipient_ref):
            self._repository.remember_direct_route(
                turn.source_ref, turn.actor_id, receipt_fingerprint
            )
            raise DirectSpaceReceipt("record the receipt as a direct transfer to the space")
        if intermediary_id is not None and intermediary_username is not None:
            raise ValueError("provide one intermediary reference")
        if intermediary_username is not None:
            intermediary_id = self._repository.resident_by_username(
                intermediary_username.removeprefix("@")
            )
        if intermediary_id is None:
            raise ValueError("identify a known resident as intermediary")
        return self._repository.record_intermediary(
            IntermediaryTransfer(
                self._identifiers.new_id(),
                turn.source_ref,
                turn.actor_id,
                intermediary_id,
                asset,
                reported_amount,
                period,
            ),
            receipt_fingerprint=receipt_fingerprint,
            bound_payment_id=turn.bound_payment_id,
        )

    def record_cash_claim(
        self, turn: BudgetTurn, *, amount: int, paid_on: date | None = None
    ) -> BudgetCase:
        if not turn.is_resident:
            self._forbid(turn)
        date_of_payment = paid_on or turn.local_date
        if date_of_payment is None:
            raise ValueError("identify the date of the cash handover")
        if turn.local_date is not None and date_of_payment > turn.local_date:
            raise ValueError("cash handover date cannot be in the future")
        evidence = ReceiptEvidence(amount, date_of_payment, None, cash_handover=True)
        payment = Payment(
            self._identifiers.new_id(),
            amount,
            (ReceiptDecision(ReceiptStatus.CLAIMED, turn.source_ref, turn.actor_id),),
        )
        return self._repository.record_claim(
            BudgetCase(payment, turn.actor_id, evidence, turn.actor_label)
        )

    def record_assertion(
        self,
        turn: BudgetTurn,
        evidence: ReceiptEvidence,
        *,
        route_id: str | None = None,
        fingerprint: str | None = None,
    ) -> BudgetCase:
        if fingerprint is not None and not evidence.cash_handover:
            self.observe_direct_attachment(turn, evidence.recipient_ref, fingerprint)
        if turn.local_date is not None and evidence.paid_on > turn.local_date:
            raise ValueError("payment date cannot be in the future")
        if evidence.cash_handover:
            raise ValueError("use the cash handover operation")
        if not evidence.recipient_ref:
            raise RecipientUnknown("identify the receipt destination")
        recipient_key = _recipient_key(evidence.recipient_ref)
        if recipient_key not in self._recipient_refs:
            raise RecipientMismatch("receipt destination differs from the space's destination")
        if recipient_key.startswith("+7"):
            evidence = replace(evidence, recipient_ref=recipient_key)
        payment = Payment(
            self._identifiers.new_id(),
            evidence.amount,
            (ReceiptDecision(ReceiptStatus.CLAIMED, turn.source_ref, turn.actor_id),),
        )
        if route_id is not None:
            route = self._repository.get_intermediary(route_id)
            if turn.actor_id not in (route.intermediary_id, self._roles.accountant_id):
                self._forbid(turn)
            payment = payment.propose(
                (
                    AllocationLine(
                        Purpose.CONTRIBUTION, evidence.amount, route.period, str(route.resident_id)
                    ),
                )
            )
        return self._repository.record_claim(
            BudgetCase(payment, turn.actor_id, evidence, turn.actor_label),
            route_id=route_id,
            fingerprint=fingerprint,
        )

    def record_known_receipt(
        self, turn: BudgetTurn, evidence: ReceiptEvidence, *, fingerprint: str | None = None
    ) -> BudgetCase:
        if fingerprint is not None and not evidence.cash_handover:
            self.observe_direct_attachment(turn, evidence.recipient_ref, fingerprint)
        self._require_accountant(turn)
        if turn.payment_id is not None:
            raise ValueError("confirm the selected payment instead of creating a receipt")
        if turn.local_date is not None and evidence.paid_on > turn.local_date:
            raise ValueError("receipt date cannot be in the future")
        if not evidence.payer_label:
            raise ValueError("identify the payer")
        if evidence.recipient_ref:
            recipient_key = _recipient_key(evidence.recipient_ref)
            if recipient_key not in self._recipient_refs:
                raise RecipientMismatch("receipt destination differs from the space's destination")
            if recipient_key.startswith("+7"):
                evidence = replace(evidence, recipient_ref=recipient_key)
        decision = ReceiptDecision(
            ReceiptStatus.CONFIRMED,
            turn.source_ref,
            turn.actor_id,
            evidence.amount,
            evidence.paid_on,
        )
        payment = Payment(self._identifiers.new_id(), evidence.amount, (decision,))
        return self._repository.record_claim(
            BudgetCase(payment, turn.actor_id, evidence), fingerprint=fingerprint
        )

    def can_record_expense(self, actor_id: int) -> bool:
        return actor_id in (self._roles.accountant_id, self._roles.expense_recorder_id)

    def capabilities(self, turn: BudgetTurn) -> tuple[str, ...]:
        roles = (
            ("accountant", turn.actor_id == self._roles.accountant_id),
            ("expense_recorder", turn.actor_id == self._roles.expense_recorder_id),
            ("administrator", turn.actor_id == self._roles.administrator_id),
            ("events_lead", turn.actor_id == self._roles.events_lead_id),
            ("resident", turn.is_resident),
        )
        return tuple(role for role, applies in roles if applies)

    def recent_transactions(
        self,
        turn: BudgetTurn,
        *,
        count: int | None = None,
        last_30_days: bool = False,
        month: date | None = None,
    ) -> JournalSnapshot:
        self.require_statistics_access(turn)
        if self._journal is None:
            raise OSError("journal reader is not configured")
        return self._journal.recent(
            today=turn.local_date or date.today(),
            count=count,
            last_30_days=last_30_days,
            month=month,
        )

    def journal_report(self, turn: BudgetTurn, query: ReportQuery) -> JournalReport:
        self.require_statistics_access(turn)
        if self._journal is None:
            raise OSError("journal reader is not configured")
        return self._journal.report(query)

    def require_statistics_access(self, turn: BudgetTurn) -> None:
        if not turn.is_resident and turn.actor_id not in (
            self._roles.accountant_id,
            self._roles.administrator_id,
        ):
            self._forbid(turn)

    def monthly_contributions(
        self, turn: BudgetTurn, month: date, *, include_names: bool = False
    ) -> tuple[int, tuple[str, ...] | None]:
        self.require_statistics_access(turn)
        if self._journal is None:
            raise OSError("journal reader is not configured")
        names = self._journal.contribution_names(month)
        return len(names), names if include_names else None

    def tariff_options(self, turn: BudgetTurn) -> tuple[TariffVersion, ...]:
        reference_date = turn.local_date
        if turn.payment_id is not None:
            reference_date = self.read_case(turn).evidence.paid_on
        if reference_date is None:
            return ()
        return tuple(
            tariff for tariff in self._tariffs.values() if tariff.active_on(reference_date)
        )

    def contribution_history(self, turn: BudgetTurn) -> dict[date, int]:
        if not turn.is_resident:
            return {}
        return self._repository.contribution_history(str(turn.actor_id))

    def accountant_cases(self, turn: BudgetTurn) -> tuple[BudgetCase, ...]:
        self._require_accountant(turn)
        return self._repository.recent_claims()

    def pending_receipts(self, turn: BudgetTurn) -> tuple[BudgetCase, ...]:
        self._require_accountant(turn)
        return self._repository.recent_claims(limit=None)

    def confirm_receipts(
        self, turn: BudgetTurn, payment_ids: tuple[str, ...]
    ) -> tuple[BatchReceiptResult, ...]:
        self._require_accountant(turn)
        if not payment_ids or any(not payment_id for payment_id in payment_ids):
            raise ValueError("select the payments to confirm")
        results = []
        for payment_id in dict.fromkeys(payment_ids):
            try:
                initial = self._repository.get(payment_id)
            except KeyError:
                results.append(BatchReceiptResult(payment_id, "not_found"))
                continue

            def change(case: BudgetCase) -> BudgetCase:
                payment = case.payment
                if payment.decision.status is not ReceiptStatus.CLAIMED:
                    return case
                decision = ReceiptDecision(
                    ReceiptStatus.CONFIRMED,
                    turn.source_ref,
                    turn.actor_id,
                    payment.claimed_amount,
                    case.evidence.paid_on,
                )
                return replace(case, payment=payment.decide(decision))

            updated = self._repository.update(initial.payment.id, change).payment
            status = updated.decision.status.value
            if (
                updated.decision.status is ReceiptStatus.CONFIRMED
                and updated.decision.source_ref != turn.source_ref
            ):
                status = "already_confirmed"
            results.append(
                BatchReceiptResult(
                    payment_id, status, updated.cash_amount, bool(updated.factual_lines)
                )
            )
        return tuple(results)

    def select_accountant_case(self, turn: BudgetTurn, payment_id: str) -> BudgetCase:
        self._require_accountant(turn)
        return self._repository.get(payment_id)

    def read_case(self, turn: BudgetTurn) -> BudgetCase:
        case = self._repository.get(self._bound_id(turn))
        if not case.credits(turn.actor_id):
            self._check_case_access(turn, case)
        return case

    def record_allocation(
        self,
        turn: BudgetTurn,
        lines: tuple[AllocationLine, ...],
        *,
        reason: str | None = None,
    ) -> BudgetCase:
        case = self._repository.get(self._bound_id(turn))
        self._check_case_access(turn, case)
        normalized = tuple(self._identify_beneficiary(turn, case, line) for line in lines)
        if self._tariffs and any(
            line.tariff_version_id is not None and line.tariff_version_id not in self._tariffs
            for line in normalized
        ):
            raise ValueError("unknown tariff version")
        accountant = turn.actor_id == self._roles.accountant_id

        def change(case: BudgetCase) -> BudgetCase:
            payment = case.payment
            donation_month = case.evidence.paid_on.replace(day=1)
            allocation = tuple(
                replace(line, period=donation_month) if line.purpose is Purpose.DONATION else line
                for line in normalized
            )
            payment = payment.agree(allocation) if accountant else payment.propose(allocation)
            return replace(case, payment=payment)

        return self._repository.update(
            self._bound_id(turn),
            change,
            allocation_edit=AllocationEditSource(turn.actor_id, turn.source_ref, reason)
            if accountant
            else None,
        )

    def _identify_beneficiary(
        self, turn: BudgetTurn, case: BudgetCase, line: AllocationLine
    ) -> AllocationLine:
        if line.purpose is not Purpose.CONTRIBUTION:
            return line
        if line.resident_id == "self":
            if turn.actor_id != case.submitted_by:
                raise ValueError("identify the beneficiary explicitly for another person's payment")
            return replace(line, resident_id=str(turn.actor_id))
        if line.resident_id and line.resident_id.startswith("@"):
            resident = self._repository.resident_by_username(line.resident_id[1:])
            if resident is None:
                raise ValueError("unknown resident username; identify the intended beneficiary")
            return replace(line, resident_id=str(resident))
        if line.resident_id is None and turn.is_resident:
            return replace(line, resident_id=str(turn.actor_id))
        return line

    def decide_from_plan_card(
        self, turn: BudgetTurn, *, received: bool, version: str
    ) -> BudgetCase:
        self._require_accountant(turn)
        status = ReceiptStatus.CONFIRMED if received else ReceiptStatus.NOT_RECEIVED

        def change(case: BudgetCase) -> BudgetCase:
            payment = case.payment
            if payment.decision.status is status:
                return case
            if version != case.confirmation_version():
                raise ValueError("payment details changed after the card was sent")
            proposed = payment.candidate
            if received and proposed and all(line.complete for line in proposed):
                payment = payment.agree(proposed)
            decision = ReceiptDecision(
                status,
                turn.source_ref,
                turn.actor_id,
                payment.claimed_amount if received else None,
                case.evidence.paid_on if received else None,
            )
            return replace(case, payment=payment.decide(decision))

        return self._repository.update(self._bound_id(turn), change)

    def record_receipt_decision(
        self,
        turn: BudgetTurn,
        status: ReceiptStatus,
        *,
        received_amount: int | None = None,
        received_on: date | None = None,
    ) -> BudgetCase:
        self._require_accountant(turn)
        if (
            received_on is not None
            and turn.local_date is not None
            and received_on > turn.local_date
        ):
            raise ValueError("receipt date cannot be in the future")
        decision = ReceiptDecision(
            status, turn.source_ref, turn.actor_id, received_amount, received_on
        )

        def change(case: BudgetCase) -> BudgetCase:
            return replace(case, payment=case.payment.decide(decision))

        return self._repository.update(self._bound_id(turn), change)

    def record_dnd_collection(
        self,
        turn: BudgetTurn,
        *,
        paid_on: date,
        target_month: date,
        master: str | None,
        entries: tuple[DndEntry, ...],
    ) -> DndCollection:
        self._require_accountant(turn)
        if turn.local_date is not None and paid_on > turn.local_date:
            raise ValueError("D&D collection date cannot be in the future")
        return self._repository.record_dnd_collection(
            DndCollection(
                self._identifiers.new_id(), turn.source_ref, paid_on, target_month, master, entries
            )
        )

    def record_expense(
        self,
        turn: BudgetTurn,
        *,
        paid_on: date,
        amount: int,
        article: str,
        purpose: ExpensePurpose,
        target_month: date | None = None,
        comment: str = "",
    ) -> Expense:
        if not self.can_record_expense(turn.actor_id):
            self._forbid(turn)
        if turn.local_date is not None and paid_on > turn.local_date:
            raise ValueError("expense date cannot be in the future")
        return self._repository.record_expense(
            Expense(
                self._identifiers.new_id(),
                turn.source_ref,
                paid_on,
                target_month if target_month is not None else paid_on.replace(day=1),
                amount,
                article,
                purpose,
                comment,
            )
        )

    def record_refund(
        self,
        turn: BudgetTurn,
        *,
        amount: int,
        paid_on: date,
        recipient: str,
        cash_location: str | None = None,
    ) -> Refund:
        self._require_accountant(turn)
        if turn.local_date is not None and paid_on > turn.local_date:
            raise ValueError("refund date cannot be in the future")
        return self._repository.record_refund(
            Refund(
                self._identifiers.new_id(),
                amount,
                paid_on,
                recipient,
                turn.source_ref,
                cash_location,
            )
        )

    def set_refund_limit(self, turn: BudgetTurn, limit: RefundLimit) -> None:
        self._require_accountant(turn)
        self._repository.set_refund_limit(RefundLimit(limit.source, limit.amount, turn.source_ref))

    def allocate_refund(
        self, turn: BudgetTurn, refund_id: str, lines: tuple[RefundLine, ...]
    ) -> None:
        self._require_accountant(turn)
        self._repository.allocate_refund(refund_id, lines)

    def _require_accountant(self, turn: BudgetTurn) -> None:
        if turn.actor_id != self._roles.accountant_id:
            self._forbid(turn)

    def report_inability(self, turn: BudgetTurn, reason: InabilityReason) -> None:
        self._notifications.record_once(
            AdminNotification(
                self._roles.administrator_id, turn.source_ref, turn.payment_id, reason
            )
        )

    def _forbid(self, turn: BudgetTurn) -> None:
        self.report_inability(turn, InabilityReason.FORBIDDEN)
        raise PermissionError("actor cannot perform this operation")

    def _check_case_access(self, turn: BudgetTurn, case: BudgetCase) -> None:
        if turn.actor_id == self._roles.accountant_id:
            return
        if turn.actor_id != case.submitted_by:
            self._forbid(turn)

    @staticmethod
    def _bound_id(turn: BudgetTurn) -> str:
        if turn.payment_id is None:
            raise ValueError("reply to a payment card or select a case with /budget_case")
        return turn.payment_id
