import unittest
from datetime import date

from hackerspace_backend.domain.budget_payment import (
    AllocationLine,
    Payment,
    Purpose,
    ReceiptDecision,
    ReceiptStatus,
)


class BudgetPaymentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.payment = Payment("p1", 60_000, (ReceiptDecision(ReceiptStatus.CLAIMED, "m1", 1),))
        self.month = date(2026, 12, 1)
        self.contribution = AllocationLine(
            Purpose.CONTRIBUTION, 40_000, self.month, "resident-1", "resident-plus"
        )
        self.donation = AllocationLine(Purpose.DONATION, 20_000, self.month)
        self.confirmation = ReceiptDecision(
            ReceiptStatus.CONFIRMED, "m2", 2, 60_000, date(2026, 12, 2)
        )

    def test_cash_precedes_agreed_monthly_allocation(self) -> None:
        proposed = self.payment.propose(
            (self.contribution, AllocationLine(Purpose.DONATION, 20_000))
        )
        self.assertEqual(
            (60_000, 0, ()),
            (proposed.plan_amount, proposed.cash_amount, proposed.factual_lines),
        )
        confirmed = proposed.decide(self.confirmation)
        self.assertEqual(
            (0, 60_000, ()),
            (confirmed.plan_amount, confirmed.cash_amount, confirmed.factual_lines),
        )
        agreed = confirmed.agree((self.contribution, self.donation))
        self.assertEqual(60_000, agreed.cash_amount)
        self.assertEqual((self.contribution, self.donation), agreed.factual_lines)
        self.assertIs(agreed, agreed.decide(self.confirmation))

    def test_nonreceipt_excludes_agreed_lines_and_claim(self) -> None:
        agreed = self.payment.agree((self.contribution, self.donation))
        rejected = agreed.decide(ReceiptDecision(ReceiptStatus.NOT_RECEIVED, "m3", 2))
        self.assertEqual(0, rejected.plan_amount)
        self.assertEqual(0, rejected.cash_amount)
        self.assertEqual((), rejected.factual_lines)
