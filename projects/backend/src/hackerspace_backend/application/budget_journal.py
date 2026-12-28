from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from threading import Lock
from time import monotonic

from hackerspace_backend.application.journal_report import (
    DateAxis,
    JournalReport,
    ReportQuery,
    build_report,
    journal_amount_minor,
)

type Cell = str | int | float


@dataclass(frozen=True)
class JournalTransaction:
    date: date
    cells: tuple[Cell, ...]
    exact_amount: Decimal | None = None
    exact_signed: Decimal | None = None


@dataclass(frozen=True)
class JournalSnapshot:
    balance: int | float
    transactions: tuple[JournalTransaction, ...]
    matching_count: int | None = None


class JournalView:
    def __init__(
        self,
        load: Callable[[], JournalSnapshot],
        revision: Callable[[], int],
        *,
        clock: Callable[[], float] = monotonic,
        period_labels: Callable[[], Mapping[date, str]] | None = None,
    ) -> None:
        self._load = load
        self._revision = revision
        self._clock = clock
        self._period_labels = period_labels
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

    def report(self, query: ReportQuery) -> JournalReport:
        labels = (
            self._period_labels()
            if query.axis is DateAxis.TARGET and self._period_labels is not None
            else {}
        )
        return build_report(self._snapshot().transactions, query, labels)

    def contribution_names(self, month: date) -> tuple[str, ...]:
        if month.day != 1:
            raise ValueError("period must be the first day of a calendar month")
        if self._period_labels is None:
            raise OSError("journal period catalog is unavailable")
        label = self._period_labels().get(month)
        if label is None:
            raise ValueError("the requested period has no configured journal label")
        totals: dict[str, int] = {}
        names: dict[str, str] = {}
        for row in self._snapshot().transactions:
            _, name, direction, amount, _, period, purpose, status, *_ = row.cells
            if (direction, period, purpose, status) != ("Приход", label, "Взнос", "Факт"):
                continue
            if not isinstance(name, str) or not isinstance(amount, int | float):
                raise ValueError("invalid contribution row in the selected period")
            name = " ".join(name.split())
            key = name.casefold()
            if not key or key in {"noname", "аноним", "анонимно"}:
                raise ValueError("a contribution in the selected period has no identifiable name")
            names.setdefault(key, name)
            minor = journal_amount_minor(
                row.exact_amount if row.exact_amount is not None else amount
            )
            totals[key] = totals.get(key, 0) + minor
        return tuple(names[key] for key in sorted(totals) if totals[key] > 0)

    def recent(
        self,
        *,
        today: date,
        count: int | None = None,
        last_30_days: bool = False,
        month: date | None = None,
    ) -> JournalSnapshot:
        if count is not None and (not 1 <= count <= 200 or last_30_days):
            raise ValueError("choose a number from 1 to 200 or the last 30 days")
        if month is not None and (month.day != 1 or last_30_days):
            raise ValueError("choose a calendar month or the last 30 days")
        snapshot = self._snapshot()
        if month is not None:
            rows = tuple(row for row in snapshot.transactions if row.date.replace(day=1) == month)
            return JournalSnapshot(snapshot.balance, rows[: count or 200], len(rows))
        if last_30_days:
            start = today - timedelta(days=29)
            rows = tuple(row for row in snapshot.transactions if start <= row.date <= today)
        else:
            rows = snapshot.transactions[: count or 20]
        return JournalSnapshot(snapshot.balance, rows)
