import json
import unittest
from dataclasses import replace
from datetime import date
from urllib.request import Request

from hackerspace_backend.adapters.budget_sheets import GoogleSheetsJournal
from hackerspace_backend.application.budget_reports import IncomingJournalRow, IncomingReport
from hackerspace_backend.domain.budget_payment import Purpose


class BudgetSheetsTest(unittest.TestCase):
    def test_replay_replaces_values_and_leaves_only_factual_rows(self) -> None:
        requests: list[Request] = []
        adapter = GoogleSheetsJournal(
            "budget-sheet", 42, lambda: "test-token", post=requests.append
        )
        may = date(2026, 5, 1)
        fact = IncomingJournalRow(
            "case",
            0,
            date(2026, 6, 1),
            "@resident",
            40_000,
            may,
            "07Май",
            Purpose.CONTRIBUTION,
            "Факт",
            "",
        )
        planned = replace(fact, amount=25_000, status="План")
        report = IncomingReport(25_000, 40_000, 0, (planned,), (fact,), 0)
        adapter.publish(report)
        adapter.publish(report)
        self.assertEqual(requests[0].data, requests[1].data)
        body = requests[0].data
        assert isinstance(body, bytes)
        payload = json.loads(body)
        (operation,) = payload["requests"]
        update = operation["updateCells"]
        self.assertEqual("userEnteredValue", update["fields"])
        self.assertEqual(
            {"sheetId": 42, "startRowIndex": 0, "startColumnIndex": 0, "endColumnIndex": 9},
            update["range"],
        )
        self.assertEqual(2, len(update["rows"]))
        cells = [
            next(iter(cell["userEnteredValue"].values())) for cell in update["rows"][1]["values"]
        ]
        self.assertEqual(list(fact.cells()), cells)
        adapter.publish(replace(report, factual_rows=()))
        body = requests[-1].data
        assert isinstance(body, bytes)
        empty = json.loads(body)["requests"][0]["updateCells"]
        self.assertEqual(update["range"], empty["range"])
        self.assertEqual(1, len(empty["rows"]))
