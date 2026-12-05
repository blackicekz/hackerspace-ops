import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from hackerspace_backend.adapters.budget_sheets import GoogleSheetsJournalReader
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget_journal import JournalView


class JournalScreenTest(unittest.TestCase):
    def test_filters_cache_and_invalidation_from_another_database_connection(self) -> None:
        today = date(2026, 12, 2)
        calls = 0
        clock = 0.0

        def load_sheet(_: object) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {
                "values": [
                    [(today - timedelta(days=days)).strftime("%d.%m.%Y"), "Test", "Приход", 100]
                    for days in reversed(range(210))
                ]
                + [["", "Текущий баланс", "", calls * 100]],
            }

        with TemporaryDirectory() as temp:
            database = Path(temp) / "journal.sqlite"
            reader_store = SqliteBudgetStore(database)
            writer_store = SqliteBudgetStore(database)
            reader = GoogleSheetsJournalReader("sheet", lambda: "secret", read=load_sheet)
            view = JournalView(reader.load, reader_store.journal_revision, clock=lambda: clock)
            default = view.recent(today=today)
            self.assertEqual(20, len(default.transactions))
            self.assertEqual(today, default.transactions[0].date)
            self.assertEqual(100, default.balance)
            self.assertEqual(200, len(view.recent(today=today, count=200).transactions))
            self.assertEqual(30, len(view.recent(today=today, last_30_days=True).transactions))
            self.assertEqual(1, calls)
            with self.assertRaises(ValueError):
                view.recent(today=today, count=201)
            writer_store.record_projection_checkpoint("journal", "completed-write")
            self.assertEqual(200, view.recent(today=today).balance)
            clock = 601.0
            self.assertEqual(300, view.recent(today=today).balance)
