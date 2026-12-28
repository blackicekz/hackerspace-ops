from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from re import fullmatch
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hackerspace_backend.application.budget_journal import JournalTransaction


_PURPOSES = frozenset(
    {
        "Взнос",
        "Донат",
        "Спонсор",
        "D&D",
        "Регулярные платежи",
        "Покупки",
        "Разовые платежи",
        "Сдельная оплата",
    }
)
_EXPENSE_ARTICLES = frozenset(
    {
        "Аренда",
        "Коммуналка",
        "Интернет",
        "Клининг",
        "Хознужды",
        "Мебель",
        "Оборудование",
        "Хобби",
        "Депозит",
    }
)


_RESIDENT_PURPOSES = frozenset({"Взнос", "Донат", "Спонсор", "D&D"})
_HANDLE = r"@[A-Za-z0-9_]{1,32}"


class DateAxis(StrEnum):
    PAID = "paid_on"
    TARGET = "target_month"


class ReportGroup(StrEnum):
    TOTAL = "total"
    MONTH = "month"
    PURPOSE = "purpose"
    EXPENSE_ARTICLE = "expense_article"
    RESIDENT = "resident"


@dataclass(frozen=True)
class ReportQuery:
    start: date
    end: date
    axis: DateAxis
    status: str = "Факт"
    purpose: str | None = None
    group: ReportGroup = ReportGroup.TOTAL
    residents: tuple[str, ...] = ()
    top: int | None = None
    purposes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.start >= self.end:
            raise ValueError("report start must precede its exclusive end")
        if self.axis is DateAxis.TARGET and (self.start.day != 1 or self.end.day != 1):
            raise ValueError("target month boundaries must be first days of months")
        if self.status not in {"Факт", "План"}:
            raise ValueError("choose Факт or План")
        if self.purpose is not None and self.purpose not in _PURPOSES:
            raise ValueError("choose a journal purpose")
        if self.group is not ReportGroup.RESIDENT:
            if self.residents or self.top is not None or self.purposes:
                raise ValueError("use group=resident for Telegram handles or a ranking")
            return
        if self.purpose and self.purposes:
            raise ValueError("use purpose or purposes")
        if not set(self.resident_purposes).issubset(_RESIDENT_PURPOSES):
            raise ValueError("choose a supported incoming purpose for the resident report")
        if not self.residents and self.resident_purposes != ("Взнос",):
            raise ValueError("specify residents to report other income")
        if self.residents and self.top is not None:
            raise ValueError("choose explicit residents or a top ranking")
        if len(self.residents) > 20 or any(not fullmatch(_HANDLE, name) for name in self.residents):
            raise ValueError("provide up to 20 Telegram handles")
        if self.top not in {None, 3, 5}:
            raise ValueError("choose top 3 or top 5")

    @property
    def resident_purposes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.purposes)) or (self.purpose or "Взнос",)


@dataclass(frozen=True)
class ReportAmounts:
    income_minor: int = 0
    expense_minor: int = 0
    count: int = 0

    @property
    def net_minor(self) -> int:
        return self.income_minor - self.expense_minor

    def __add__(self, other: "ReportAmounts") -> "ReportAmounts":
        return ReportAmounts(
            self.income_minor + other.income_minor,
            self.expense_minor + other.expense_minor,
            self.count + other.count,
        )


@dataclass(frozen=True)
class JournalReport:
    query: ReportQuery
    total: ReportAmounts
    groups: tuple[tuple[str, ReportAmounts], ...]
    unknown_period_rows: int
    by_resident_purpose: tuple[tuple[str, str, ReportAmounts], ...] = ()


def format_kzt(value: int) -> str:
    whole, fraction = divmod(abs(value), 100)
    sign = "−" if value < 0 else ""
    decimals = f",{fraction:02d}" if fraction else ""
    digits = f"{whole:,}".replace(",", " ")
    return f"{sign}{digits}{decimals}"


def journal_amount_minor(value: object) -> int:
    """Convert exact journal money to integer tiyn without rounding."""
    if not isinstance(value, str | int | float | Decimal) or isinstance(value, bool):
        raise ValueError("invalid monetary value in journal")
    try:
        amount = Decimal(str(value))
        numerator, denominator = amount.as_integer_ratio()
    except (InvalidOperation, ValueError, OverflowError) as error:
        raise ValueError("invalid monetary value in journal") from error
    minor, remainder = divmod(numerator * 100, denominator)
    if remainder:
        raise ValueError("journal amounts must be exact to one tiyn")
    return minor


def build_report(
    rows: tuple["JournalTransaction", ...], query: ReportQuery, labels: Mapping[date, str]
) -> JournalReport:
    months = {label: month for month, label in labels.items()}
    if query.axis is DateAxis.TARGET and not months:
        raise ValueError("target period catalog is unavailable")
    if query.axis is DateAxis.TARGET and len(months) != len(labels):
        raise ValueError("ambiguous target period labels")
    groups: dict[str, ReportAmounts] = defaultdict(ReportAmounts)
    residents = {name.casefold(): name for name in query.residents}
    if query.group is ReportGroup.RESIDENT:
        groups.update((name, ReportAmounts()) for name in residents.values())
    ranking = query.group is ReportGroup.RESIDENT and not query.residents
    resident_purposes = frozenset(query.resident_purposes)
    breakdown: dict[tuple[str, str], ReportAmounts] = defaultdict(ReportAmounts)
    total = ReportAmounts()
    unknown = 0
    for row in rows:
        _, name, direction, amount, signed, label, purpose, status, *_ = row.cells
        if status != query.status or (query.purpose and purpose != query.purpose):
            continue
        if query.group is ReportGroup.EXPENSE_ARTICLE and direction != "Расход":
            continue
        handle = str(name).strip()
        handle_key = handle.casefold()
        if query.group is ReportGroup.RESIDENT:
            if direction != "Приход" or purpose not in resident_purposes:
                continue
            if ranking:
                if not fullmatch(_HANDLE, handle):
                    continue
            elif handle_key not in residents:
                continue
        period = row.date if query.axis is DateAxis.PAID else months.get(str(label).strip())
        if period is None:
            unknown += 1
            continue
        if not query.start <= period < query.end:
            continue
        actual_amount = journal_amount_minor(
            row.exact_amount if row.exact_amount is not None else amount
        )
        recorded_signed = row.exact_signed if row.exact_signed is not None else signed
        expected_signed = actual_amount if direction == "Приход" else -actual_amount
        if recorded_signed != "" and journal_amount_minor(recorded_signed) != expected_signed:
            raise ValueError("journal amount and signed amount disagree")
        movement = (
            ReportAmounts(actual_amount, 0, 1)
            if direction == "Приход"
            else ReportAmounts(0, actual_amount, 1)
        )
        total += movement
        category = str(purpose) if purpose in _PURPOSES else "Прочие назначения"
        if query.group is ReportGroup.MONTH:
            groups[period.strftime("%Y-%m")] += movement
        elif query.group is ReportGroup.PURPOSE:
            groups[category] += movement
        elif query.group is ReportGroup.RESIDENT:
            resident_name = residents.get(handle_key, handle_key)
            groups[resident_name] += movement
            if len(resident_purposes) > 1:
                breakdown[resident_name, str(purpose)] += movement
        elif query.group is ReportGroup.EXPENSE_ARTICLE:
            label = str(name) if name in _EXPENSE_ARTICLES else category
            groups[label] += movement
    if ranking:
        ranked = sorted(
            ((name, amounts) for name, amounts in groups.items() if amounts.income_minor > 0),
            key=lambda item: (-item[1].income_minor, item[0].casefold()),
        )
        return JournalReport(query, total, tuple(ranked[: query.top or 3]), unknown)
    return JournalReport(
        query,
        total,
        tuple(sorted(groups.items())),
        unknown,
        tuple((name, purpose, amounts) for (name, purpose), amounts in sorted(breakdown.items())),
    )
