from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from threading import Lock
from time import monotonic

type Cell = str | int | float


@dataclass(frozen=True)
class JournalTransaction:
    date: date
    cells: tuple[Cell, ...]


@dataclass(frozen=True)
class JournalSnapshot:
    balance: int | float
    transactions: tuple[JournalTransaction, ...]


class JournalView:
    def __init__(
        self,
        load: Callable[[], JournalSnapshot],
        revision: Callable[[], int],
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._load = load
        self._revision = revision
        self._clock = clock
        self._lock = Lock()
        self._cached: tuple[int, float, JournalSnapshot] | None = None

    def _snapshot(self) -> JournalSnapshot:
        with self._lock:
            for _ in range(2):
                revision = self._revision()
                if self._cached is not None:
                    saved_revision, expires, snapshot = self._cached
                    if revision == saved_revision and self._clock() < expires:
                        return snapshot
                snapshot = self._load()
                if self._revision() == revision:
                    self._cached = revision, self._clock() + 600, snapshot
                    return snapshot
        raise OSError("journal changed while reading")

    def recent(
        self, *, today: date, count: int | None = None, last_30_days: bool = False
    ) -> JournalSnapshot:
        if count is not None and (not 1 <= count <= 200 or last_30_days):
            raise ValueError("choose a number from 1 to 200 or the last 30 days")
        snapshot = self._snapshot()
        if last_30_days:
            start = today - timedelta(days=29)
            rows = tuple(row for row in snapshot.transactions if start <= row.date <= today)
        else:
            rows = snapshot.transactions[: count or 20]
        return JournalSnapshot(snapshot.balance, rows)
