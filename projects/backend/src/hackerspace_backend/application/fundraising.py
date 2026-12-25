from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from hackerspace_backend.application.budget_journal import JournalSnapshot, JournalTransaction

_RENT = Decimal(650_000)


@dataclass(frozen=True)
class MonthlyMovements:
    income: Decimal
    expenses: Decimal

    @property
    def net(self) -> Decimal:
        return self.income - self.expenses


@dataclass(frozen=True)
class FundraisingFacts:
    month: date
    balance: Decimal
    rent_target: Decimal
    has_period_label: bool
    rent_covered: bool
    next_rent_covered: bool
    monthly: MonthlyMovements | None


def _amount(row: JournalTransaction) -> Decimal:
    return row.exact_amount if row.exact_amount is not None else Decimal(str(row.cells[3]))


class FundraisingBudget:
    def __init__(
        self,
        read: Callable[[], JournalSnapshot],
        periods: Callable[[], Mapping[date, str]],
        require_manual_access: Callable[[int], None],
    ) -> None:
        self._read = read
        self._periods = periods
        self._require_manual_access = require_manual_access

    def manual(self, today: date, *, actor_id: int) -> FundraisingFacts:
        self._require_manual_access(actor_id)
        return self._facts(today, monthly=False)

    def scheduled(self, today: date, *, monthly: bool = False) -> FundraisingFacts:
        return self._facts(today, monthly=monthly)

    def _facts(self, today: date, *, monthly: bool) -> FundraisingFacts:
        journal = self._read()
        balance = Decimal(str(journal.balance))
        month = today.replace(day=1)
        label = self._periods().get(month)
        factual = tuple(row for row in journal.transactions if row.cells[7] == "Факт")
        paid = sum(
            (
                _amount(row)
                for row in factual
                if row.date <= today
                and row.cells[1:3] == ("Аренда", "Расход")
                and row.cells[5] == label
                and row.cells[6] == "Регулярные платежи"
            ),
            Decimal(0),
        )
        remaining = max(Decimal(0), _RENT - paid)
        movements = None
        if monthly:
            rows = tuple(row for row in factual if month <= row.date <= today)
            movements = MonthlyMovements(
                sum((_amount(row) for row in rows if row.cells[2] == "Приход"), Decimal(0)),
                sum((_amount(row) for row in rows if row.cells[2] == "Расход"), Decimal(0)),
            )
        return FundraisingFacts(
            month,
            balance,
            _RENT,
            label is not None,
            paid >= _RENT or balance >= remaining,
            balance >= _RENT,
            movements,
        )
