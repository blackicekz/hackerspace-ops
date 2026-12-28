from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class DndEntry:
    player: str
    amount: int

    def __post_init__(self) -> None:
        if not self.player.strip() or self.amount <= 0:
            raise ValueError("each D&D entry requires a player label and a positive amount")


@dataclass(frozen=True)
class DndCollection:
    id: str
    source_ref: str
    paid_on: date
    target_month: date
    master: str | None
    entries: tuple[DndEntry, ...]

    @property
    def turnover(self) -> int:
        return sum(line.amount for line in self.entries)

    def __post_init__(self) -> None:
        if self.target_month.day != 1 or not self.entries:
            raise ValueError("D&D needs a target month and at least one entry")
        if self.master is not None and not self.master.strip():
            raise ValueError("identify the game master who holds the collection")
