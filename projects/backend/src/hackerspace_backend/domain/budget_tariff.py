from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class TariffVersion:
    id: str
    name: str
    amount: int
    starts_on: date
    ends_before: date | None = None

    def __post_init__(self) -> None:
        if not self.id or not self.name or self.amount <= 0:
            raise ValueError("tariff needs an ID, name and positive amount")
        if self.ends_before is not None and self.ends_before <= self.starts_on:
            raise ValueError("tariff end must follow its start")

    def active_on(self, day: date) -> bool:
        return self.starts_on <= day and (self.ends_before is None or day < self.ends_before)
