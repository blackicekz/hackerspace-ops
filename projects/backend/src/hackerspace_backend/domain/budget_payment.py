from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum


class ReceiptStatus(StrEnum):
    CLAIMED = "claimed"
    CONFIRMED = "confirmed"
    NOT_RECEIVED = "not_received"


class Purpose(StrEnum):
    CONTRIBUTION = "contribution"
    DONATION = "donation"


@dataclass(frozen=True)
class AllocationLine:
    purpose: Purpose
    amount: int
    period: date | None = None
    resident_id: str | None = None
    tariff_version_id: str | None = None
    comment: str = ""

    def __post_init__(self) -> None:
        if self.amount <= 0:
            raise ValueError("allocation amount must be positive")
        if self.period is not None and self.period.day != 1:
            raise ValueError("target period must be the first day of a month")

    @property
    def complete(self) -> bool:
        return self.period is not None and (
            self.purpose is Purpose.DONATION or bool(self.resident_id)
        )


@dataclass(frozen=True)
class ReceiptDecision:
    status: ReceiptStatus
    source_ref: str
    actor_id: int
    received_amount: int | None = None
    received_on: date | None = None

    def __post_init__(self) -> None:
        if self.status is ReceiptStatus.CONFIRMED:
            if self.received_amount is None or self.received_amount <= 0:
                raise ValueError("confirmation requires a positive received amount")
            if self.received_on is None:
                raise ValueError("confirmation requires the actual receipt date")
        elif self.received_amount is not None or self.received_on is not None:
            raise ValueError("only confirmation can carry actual receipt details")


@dataclass(frozen=True)
class Payment:
    id: str
    claimed_amount: int
    decisions: tuple[ReceiptDecision, ...]
    candidate: tuple[AllocationLine, ...] = ()
    agreed: tuple[AllocationLine, ...] = ()

    def __post_init__(self) -> None:
        if self.claimed_amount <= 0:
            raise ValueError("claimed amount must be positive")
        if not self.decisions:
            raise ValueError("payment requires a receipt decision")

    @property
    def decision(self) -> ReceiptDecision:
        return self.decisions[-1]

    @property
    def cash_amount(self) -> int:
        return self.decision.received_amount or 0

    @property
    def plan_amount(self) -> int:
        return self.claimed_amount if self.decision.status is ReceiptStatus.CLAIMED else 0

    @property
    def factual_lines(self) -> tuple[AllocationLine, ...]:
        if self.cash_amount and sum(line.amount for line in self.agreed) == self.cash_amount:
            return self.agreed
        return ()

    def propose(self, lines: tuple[AllocationLine, ...]) -> "Payment":
        self._validate_total(lines)
        return replace(self, candidate=lines)

    def agree(self, lines: tuple[AllocationLine, ...]) -> "Payment":
        self._validate_total(lines)
        if not all(line.complete for line in lines):
            raise ValueError("agreement requires complete allocation lines")
        return replace(self, agreed=lines, candidate=())

    def _validate_total(self, lines: tuple[AllocationLine, ...]) -> None:
        if self.decision.status is ReceiptStatus.NOT_RECEIVED:
            raise ValueError("payment was not received")
        if sum(line.amount for line in lines) != (self.cash_amount or self.claimed_amount):
            raise ValueError("allocation must equal the payment amount")

    def decide(self, decision: ReceiptDecision) -> "Payment":
        if decision == self.decision:
            return self
        if self.decision.status is not ReceiptStatus.CLAIMED:
            raise ValueError("changing a final receipt decision requires manual review")
        if decision.status is ReceiptStatus.CLAIMED:
            raise ValueError("receipt decision must resolve the claim")
        if decision.received_amount is not None and decision.received_amount < self.claimed_amount:
            raise ValueError("partial receipt requires manual review")
        return replace(self, decisions=(*self.decisions, decision))
