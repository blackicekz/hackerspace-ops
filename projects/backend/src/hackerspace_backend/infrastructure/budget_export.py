import argparse
import hashlib
import json
import logging
import os
import sqlite3
from collections.abc import Callable
from datetime import date
from pathlib import Path
from time import sleep

from hackerspace_backend.adapters.budget_sheets import (
    GoogleSheetsAppendJournal,
    GoogleSheetsJournal,
)
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget_reports import IncomingReport, project_incoming

_LOG = logging.getLogger(__name__)


class JournalSync:
    def __init__(
        self,
        store: SqliteBudgetStore,
        destination: str,
        projection: Callable[[], IncomingReport],
        publish: Callable[[IncomingReport], None],
    ) -> None:
        self._store = store
        self._destination = destination
        self._projection = projection
        self._publish = publish

    def run_once(self, *, force: bool = False) -> bool:
        report = self._projection()
        contents = json.dumps(
            [
                [(row.case_id, row.position, row.cells()) for row in report.planned_rows],
                [(row.case_id, row.position, row.cells()) for row in report.factual_rows],
                sorted(report.rejected_cases),
            ],
            ensure_ascii=False,
        )
        fingerprint = hashlib.sha256(contents.encode()).hexdigest()
        if not force and self._store.projection_checkpoint(self._destination) == fingerprint:
            return False
        self._publish(report)
        self._store.record_projection_checkpoint(self._destination, fingerprint)
        return True

    def watch(self, interval: int) -> None:
        while True:
            try:
                self.run_once()
            except (OSError, ValueError, KeyError, sqlite3.OperationalError):
                _LOG.warning("Budget journal sync failed. Will retry.")
            sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish the budget's factual journal snapshot.")
    parser.add_argument("database", type=Path)
    parser.add_argument("catalog", type=Path, help="JSON with payment names and period labels")
    parser.add_argument("spreadsheet_id")
    parser.add_argument("projection_tab_id", type=int)
    parser.add_argument("--append-journal", action="store_true")
    parser.add_argument("--watch", type=int, metavar="SECONDS", help="poll for journal changes")
    parser.add_argument(
        "--access-token-file", type=Path, help="read a fresh OAuth token per request"
    )
    arguments = parser.parse_args()
    if not arguments.database.is_file():
        parser.error("budget database does not exist")
    if arguments.watch is not None and arguments.watch <= 0:
        parser.error("--watch must be a positive number of seconds")
    store = SqliteBudgetStore(arguments.database)

    def projection() -> IncomingReport:
        catalog = json.loads(arguments.catalog.read_text(encoding="utf-8"))
        cases, refunds = store.report_snapshot()
        return project_incoming(
            cases,
            counterparties=catalog["counterparties"],
            period_labels={
                date.fromisoformat(month): label
                for month, label in catalog["period_labels"].items()
            },
            refunds=refunds,
            expenses=store.expense_snapshot(),
            include_plan=arguments.append_journal,
        )

    token_path: Path | None = arguments.access_token_file

    def access_token() -> str:
        if token_path is not None:
            return token_path.read_text(encoding="utf-8").strip()
        return os.environ["GOOGLE_SHEETS_ACCESS_TOKEN"]

    sheet_type = GoogleSheetsAppendJournal if arguments.append_journal else GoogleSheetsJournal
    sheet = sheet_type(arguments.spreadsheet_id, arguments.projection_tab_id, access_token)
    sync = JournalSync(
        store,
        f"{arguments.spreadsheet_id}:{arguments.projection_tab_id}:{arguments.append_journal}",
        projection,
        sheet.publish,
    )
    if arguments.watch is None:
        sync.run_once(force=True)
    else:
        sync.watch(arguments.watch)


if __name__ == "__main__":
    main()
