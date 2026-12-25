import json
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request

from hackerspace_backend.adapters.budget_sheets import (
    GoogleSheetsAppendJournal,
    GoogleSheetsJournal,
    GoogleSheetsJournalReader,
    payment_row_note,
)
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget_reports import IncomingJournalRow, IncomingReport
from hackerspace_backend.domain.budget_payment import (
    AllocationLine,
    Payment,
    Purpose,
    ReceiptDecision,
    ReceiptStatus,
)
from hackerspace_backend.infrastructure.budget_export import JournalSync


class BudgetSheetsTest(unittest.TestCase):
    def test_receipt_lookup_requires_all_matching_factual_markers_without_balance(self) -> None:
        month = date(2026, 12, 1)
        payment = Payment(
            "case",
            40_000,
            (ReceiptDecision(ReceiptStatus.CONFIRMED, "test", 2, 40_000, month),),
            agreed=(
                AllocationLine(Purpose.CONTRIBUTION, 30_000, month, "1"),
                AllocationLine(Purpose.DONATION, 10_000, month),
            ),
        )
        second_status = "План"

        def read(request: Request) -> dict[str, object]:
            self.assertIn("H%3AH", request.full_url)
            rows = [
                {
                    "values": [
                        {
                            "note": payment_row_note(
                                payment.id, i, line.amount, month, line.purpose
                            ),
                            "effectiveValue": {"stringValue": status},
                        }
                    ]
                }
                for i, (line, status) in enumerate(
                    zip(payment.agreed, ("Факт", second_status), strict=True)
                )
            ]
            return {"sheets": [{"data": [{"startColumn": 7, "rowData": rows}]}]}

        reader = GoogleSheetsJournalReader("test-sheet", lambda: "test-token", read=read)
        self.assertFalse(reader.has_factual_payment(payment))
        second_status = "Факт"
        self.assertTrue(reader.has_factual_payment(payment))
        self.assertFalse(reader.has_factual_payment(replace(payment, id="another-case")))
        self.assertFalse(reader.has_factual_payment(replace(payment, agreed=())))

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

    def test_sync_retries_after_failure_and_remembers_success_after_restart(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            target = "test-sheet:42"
            sent: list[IncomingReport] = []
            report = IncomingReport(0, 0, 0, (), (), 0)
            unavailable = True

            def publish(snapshot: IncomingReport) -> None:
                if unavailable:
                    raise OSError("test transport unavailable")
                sent.append(snapshot)

            store = SqliteBudgetStore(path)
            sync = JournalSync(store, target, lambda: report, publish)
            with self.assertRaises(OSError):
                sync.run_once()
            self.assertIsNone(store.projection_checkpoint(target))

            unavailable = False
            reopened = SqliteBudgetStore(path)
            sync = JournalSync(reopened, target, lambda: report, publish)
            self.assertTrue(sync.run_once())
            self.assertFalse(sync.run_once())
            self.assertEqual([report], sent)

            month = date(2026, 12, 1)
            row = IncomingJournalRow(
                "case",
                0,
                month,
                "@resident",
                40_000,
                month,
                "22Декабрь",
                Purpose.CONTRIBUTION,
                "Факт",
                "",
            )
            report = replace(report, factual_rows=(row,), confirmed_amount=40_000)
            reopened_again = SqliteBudgetStore(path)
            self.assertTrue(JournalSync(reopened_again, target, lambda: report, publish).run_once())
            self.assertEqual(report, sent[-1])

    def test_append_journal_owns_only_marked_rows_and_updates_status(self) -> None:
        requests: list[Request] = []
        manual = {"userEnteredValue": {"stringValue": "План"}}
        rows = [{"values": [manual]}]
        grid = {
            "sheets": [
                {
                    "properties": {"sheetId": 42},
                    "data": [
                        {"startColumn": 7, "startRow": 10, "rowData": rows},
                        {
                            "startColumn": 1,
                            "startRow": 11,
                            "rowData": [
                                {
                                    "values": [
                                        {"userEnteredValue": {"stringValue": "Текущий баланс"}}
                                    ]
                                }
                            ],
                        },
                    ],
                }
            ],
        }
        adapter = GoogleSheetsAppendJournal(
            "budget-sheet", 42, lambda: "test-token", read=lambda _: grid, post=requests.append
        )
        month = date(2026, 12, 1)
        plan = IncomingJournalRow(
            "receipt",
            0,
            month,
            "@resident",
            25_000,
            month,
            "22Декабрь",
            Purpose.CONTRIBUTION,
            "План",
            "",
        )
        report = IncomingReport(25_000, 0, 0, (plan,), (), 0)

        def last_operations() -> list[object]:
            body = requests[-1].data
            assert isinstance(body, bytes)
            operations: list[object] = json.loads(body)["requests"]
            return operations

        adapter.publish(report)
        body = requests[-1].data
        assert isinstance(body, bytes)
        insert, write = json.loads(body)["requests"]
        self.assertEqual(
            {"sheetId": 42, "dimension": "ROWS", "startIndex": 11, "endIndex": 12},
            insert["insertDimension"]["range"],
        )
        self.assertTrue(insert["insertDimension"]["inheritFromBefore"])
        self.assertEqual(11, write["updateCells"]["start"]["rowIndex"])
        appended = write["updateCells"]["rows"][0]["values"]
        status_cell = appended[7]
        rows.append({"values": [status_cell]})
        adapter.publish(report)
        self.assertEqual(1, len(requests))

        rejected = replace(report, planned_rows=(), rejected_cases=frozenset({"receipt"}))
        confirmed = replace(report, planned_rows=(), factual_rows=(replace(plan, status="Факт"),))
        for status, snapshot in (("Не подтверждено", rejected), ("Факт", confirmed)):
            adapter.publish(snapshot)
            self.assertEqual(
                [
                    {
                        "updateCells": {
                            "start": {"sheetId": 42, "rowIndex": 11, "columnIndex": 7},
                            "rows": [{"values": [{"userEnteredValue": {"stringValue": status}}]}],
                            "fields": "userEnteredValue",
                        }
                    }
                ],
                last_operations(),
            )
