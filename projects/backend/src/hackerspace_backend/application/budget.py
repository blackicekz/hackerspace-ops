from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from typing import Protocol

from hackerspace_backend.application.ports import IdentifierGenerator
from hackerspace_backend.domain.budget_payment import (
    AllocationLine,
    Payment,
    Purpose,
    ReceiptDecision,
    ReceiptStatus,
)
from hackerspace_backend.domain.budget_refund import Refund, RefundLimit, RefundLine
from hackerspace_backend.domain.budget_tariff import TariffVersion


@dataclass(frozen=True)
class BudgetRoles:
    accountant_id: int
    administrator_id: int
    events_lead_id: int


@dataclass(frozen=True)
class BudgetTurn:
    """Context bound by the trusted ingress before exposing tools to the agent."""

    actor_id: int
    source_ref: str
    is_resident: bool = False
    payment_id: str | None = None
    local_date: date | None = None


@dataclass(frozen=True)
class ReceiptEvidence:
    amount: int
    paid_on: date
    recipient_ref: str | None
    transaction_ref: str | None = None


@dataclass(frozen=True)
class BudgetCase:
    payment: Payment
    submitted_by: int
    evidence: ReceiptEvidence


class BudgetRepository(Protocol):
    def recent_claims(self) -> tuple[BudgetCase, ...]: ...

    def contribution_history(self, resident_id: str) -> dict[date, int]: ...

    def record_claim(self, case: BudgetCase) -> BudgetCase: ...

    def record_refund(self, refund: Refund) -> Refund: ...

    def set_refund_limit(self, limit: RefundLimit) -> None: ...

    def allocate_refund(self, refund_id: str, lines: tuple[RefundLine, ...]) -> None: ...

    def get(self, payment_id: str) -> BudgetCase: ...

    def update(self, payment_id: str, change: Callable[[BudgetCase], BudgetCase]) -> BudgetCase: ...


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


class RecipientUnknown(ValueError):
    pass


class RecipientMismatch(ValueError):
    pass


class Budget:
    def __init__(
        self,
        repository: BudgetRepository,
        identifiers: IdentifierGenerator,
        notifications: BudgetNotifications,
        roles: BudgetRoles,
        recipient_refs: frozenset[str],
        tariffs: tuple[TariffVersion, ...] = (),
    ) -> None:
        self._repository = repository
        self._identifiers = identifiers
        self._notifications = notifications
        self._roles = roles
        self._recipient_refs = recipient_refs
        self._tariffs = {tariff.id: tariff for tariff in tariffs}
        if len(self._tariffs) != len(tariffs):
            raise ValueError("tariff IDs must be unique")

    def record_assertion(self, turn: BudgetTurn, evidence: ReceiptEvidence) -> BudgetCase:
        if not evidence.recipient_ref:
            raise RecipientUnknown("identify the receipt destination")
        if evidence.recipient_ref not in self._recipient_refs:
            raise RecipientMismatch("receipt destination differs from the space's destination")
        payment = Payment(
            self._identifiers.new_id(),
            evidence.amount,
            (ReceiptDecision(ReceiptStatus.CLAIMED, turn.source_ref, turn.actor_id),),
        )
        return self._repository.record_claim(BudgetCase(payment, turn.actor_id, evidence))

    def capabilities(self, turn: BudgetTurn) -> tuple[str, ...]:
        roles = (
            ("accountant", turn.actor_id == self._roles.accountant_id),
            ("administrator", turn.actor_id == self._roles.administrator_id),
            ("events_lead", turn.actor_id == self._roles.events_lead_id),
            ("resident", turn.is_resident),
        )
        return tuple(role for role, applies in roles if applies)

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

    def select_accountant_case(self, turn: BudgetTurn, payment_id: str) -> BudgetCase:
        self._require_accountant(turn)
        return self._repository.get(payment_id)

    def read_case(self, turn: BudgetTurn) -> BudgetCase:
        case = self._repository.get(self._bound_id(turn))
        self._check_case_access(turn, case)
        return case

    def record_allocation(
        self,
        turn: BudgetTurn,
        lines: tuple[AllocationLine, ...],
    ) -> BudgetCase:
        self.read_case(turn)
        normalized = tuple(
            replace(line, resident_id=str(turn.actor_id))
            if turn.is_resident and line.purpose is Purpose.CONTRIBUTION and not line.resident_id
            else line
            for line in lines
        )
        if self._tariffs and any(
            line.tariff_version_id is not None and line.tariff_version_id not in self._tariffs
            for line in normalized
        ):
            raise ValueError("unknown tariff version")
        accountant = turn.actor_id == self._roles.accountant_id

        def change(case: BudgetCase) -> BudgetCase:
            payment = case.payment
            if accountant:
                payment = payment.agree(normalized)
            else:
                if any(line.purpose is Purpose.DONATION and line.period for line in normalized):
                    raise ValueError("the accountant assigns donation periods")
                payment = payment.propose(normalized)
            return BudgetCase(payment, case.submitted_by, case.evidence)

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
        decision = ReceiptDecision(
            status, turn.source_ref, turn.actor_id, received_amount, received_on
        )

        def change(case: BudgetCase) -> BudgetCase:
            return BudgetCase(case.payment.decide(decision), case.submitted_by, case.evidence)

        return self._repository.update(self._bound_id(turn), change)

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
