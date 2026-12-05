from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Refund:
    id: str
    amount: int
    paid_on: date
    recipient: str
    source_ref: str
    cash_location: str | None = None

    def __post_init__(self) -> None:
        if self.amount <= 0 or not self.recipient or not self.source_ref:
            raise ValueError("refund requires a positive amount, recipient and source")


@dataclass(frozen=True)
class ContributionSource:
    payment_id: str
    position: int


@dataclass(frozen=True)
class RefundLimit:
    source: ContributionSource
    amount: int
    decision_ref: str


@dataclass(frozen=True)
class RefundLine:
    source: ContributionSource
    amount: int

    def __post_init__(self) -> None:
        if self.amount <= 0:
            raise ValueError("refund line must be positive")


@dataclass(frozen=True)
class AllocatedRefund:
    refund: Refund
    lines: tuple[RefundLine, ...]
