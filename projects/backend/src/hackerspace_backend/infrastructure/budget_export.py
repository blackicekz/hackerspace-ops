import argparse
import json
import os
from datetime import date
from pathlib import Path

from hackerspace_backend.adapters.budget_sheets import GoogleSheetsJournal
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget_reports import project_incoming


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish the budget's factual journal snapshot.")
    parser.add_argument("database", type=Path)
    parser.add_argument("catalog", type=Path, help="JSON with payment names and period labels")
    parser.add_argument("spreadsheet_id")
    parser.add_argument("projection_tab_id", type=int)
    arguments = parser.parse_args()
    if not arguments.database.is_file():
        parser.error("budget database does not exist")
    catalog = json.loads(arguments.catalog.read_text(encoding="utf-8"))
    cases, refunds = SqliteBudgetStore(arguments.database).report_snapshot()
    report = project_incoming(
        cases,
        counterparties=catalog["counterparties"],
        period_labels={
            date.fromisoformat(month): label for month, label in catalog["period_labels"].items()
        },
        refunds=refunds,
    )
    GoogleSheetsJournal(
        arguments.spreadsheet_id,
        arguments.projection_tab_id,
        lambda: os.environ["GOOGLE_SHEETS_ACCESS_TOKEN"],
    ).publish(report)


if __name__ == "__main__":
    main()
