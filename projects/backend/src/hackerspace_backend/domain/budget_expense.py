from dataclasses import dataclass
from datetime import date
from enum import StrEnum


class ExpensePurpose(StrEnum):
    REGULAR = "Регулярные платежи"
    PURCHASE = "Покупки"
    ONE_OFF = "Разовые платежи"


_REGULAR = frozenset({"Аренда", "Коммуналка", "Интернет", "Клининг", "Хознужды"})
_PURCHASES = frozenset({"Мебель", "Оборудование", "Хобби"})


@dataclass(frozen=True)
class Expense:
    id: str
    source_ref: str
    paid_on: date
    target_month: date
    amount: int
    article: str
    purpose: ExpensePurpose
    comment: str = ""

    def __post_init__(self) -> None:
        if self.amount <= 0 or self.target_month.day != 1 or not self.article.strip():
            raise ValueError("expense requires a positive amount, month and article")
        expected = ExpensePurpose.ONE_OFF
        if self.article in _REGULAR:
            expected = ExpensePurpose.REGULAR
        elif self.article in _PURCHASES:
            expected = ExpensePurpose.PURCHASE
        if self.purpose is not expected:
            raise ValueError("expense article does not match its purpose")
        if (
            self.purpose is not ExpensePurpose.REGULAR or self.article == "Хознужды"
        ) and not self.comment.strip():
            raise ValueError("describe what was purchased or why it was paid")
