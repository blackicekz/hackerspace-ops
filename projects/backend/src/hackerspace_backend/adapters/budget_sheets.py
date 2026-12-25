import hashlib
import json
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from urllib.parse import quote
from urllib.request import Request, urlopen

from hackerspace_backend.application.budget_journal import JournalSnapshot, JournalTransaction
from hackerspace_backend.application.budget_reports import IncomingReport
from hackerspace_backend.domain.budget_payment import Payment

_COLUMNS = (
    "Дата",
    "Наименование",
    "Тип",
    "Сумма",
    "СуммаИтог",
    "Целевой период",
    "Назначение",
    "План/Факт",
    "Комментарий",
)


def _post(request: Request) -> None:
    with urlopen(request, timeout=30) as response:
        response.read()


class GoogleSheetsJournal:
    """Replace A:I in a dedicated projection tab with one atomic values update."""

    def __init__(
        self,
        spreadsheet_id: str,
        sheet_id: int,
        access_token: Callable[[], str],
        *,
        post: Callable[[Request], None] = _post,
    ) -> None:
        self._url = (
            "https://sheets.googleapis.com/v4/spreadsheets/"
            f"{quote(spreadsheet_id, safe='')}:batchUpdate"
        )
        self._sheet_id = sheet_id
        self._access_token = access_token
        self._post = post

    def publish(self, report: IncomingReport) -> None:
        cell_rows = [_COLUMNS, *(row.cells() for row in report.factual_rows)]
        payload = {
            "requests": [
                {
                    "updateCells": {
                        "range": {
                            "sheetId": self._sheet_id,
                            "startRowIndex": 0,
                            "startColumnIndex": 0,
                            "endColumnIndex": len(_COLUMNS),
                        },
                        "rows": [
                            {
                                "values": [
                                    {
                                        "userEnteredValue": {
                                            "stringValue"
                                            if isinstance(cell, str)
                                            else "numberValue": cell
                                        }
                                    }
                                    for cell in row
                                ]
                            }
                            for row in cell_rows
                        ],
                        "fields": "userEnteredValue",
                    }
                }
            ]
        }
        self._post(
            Request(
                self._url,
                data=json.dumps(payload, ensure_ascii=False).encode(),
                headers={
                    "Authorization": f"Bearer {self._access_token()}",
                    "Content-Type": "application/json",
                },
            )
        )


def _read(request: Request) -> dict[str, Any]:
    with urlopen(request, timeout=30) as response:
        result = json.load(response)
    return dict(result)


def payment_row_note(case_id: str, position: int, amount: int, month: date, purpose: str) -> str:
    identity = json.dumps([position, amount, month.isoformat(), purpose])
    return f"space-budget:{case_id}:{hashlib.sha256(identity.encode()).hexdigest()}"


class GoogleSheetsAppendJournal:
    """Synchronize bot-owned journal rows using notes in the status column."""

    def __init__(
        self,
        spreadsheet_id: str,
        sheet_id: int,
        access_token: Callable[[], str],
        *,
        read: Callable[[Request], dict[str, Any]] = _read,
        post: Callable[[Request], None] = _post,
    ) -> None:
        self._url = (
            f"https://sheets.googleapis.com/v4/spreadsheets/{quote(spreadsheet_id, safe='')}"
        )
        self._sheet_id = sheet_id
        self._access_token = access_token
        self._read = read
        self._post = post

    def _request(self, endpoint: str, body: dict[str, Any]) -> Request:
        return Request(
            self._url + endpoint,
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={
                "Authorization": f"Bearer {self._access_token()}",
                "Content-Type": "application/json",
            },
        )

    def publish(self, report: IncomingReport) -> None:
        grid = self._read(
            self._request(
                ":getByDataFilter?fields=sheets(properties(sheetId),"
                "data(startRow,startColumn,rowData(values(note,userEnteredValue))))",
                {
                    "dataFilters": [
                        {
                            "gridRange": {
                                "sheetId": self._sheet_id,
                                "startColumnIndex": column,
                                "endColumnIndex": column + 1,
                            }
                        }
                        for column in (1, 7)
                    ],
                    "includeGridData": True,
                },
            )
        )
        existing: dict[str, tuple[int, str]] = {}
        balance_rows: list[int] = []
        sheets = grid.get("sheets", [])
        if len(sheets) != 1 or sheets[0]["properties"]["sheetId"] != self._sheet_id:
            raise ValueError("journal sheet mismatch")
        for block in sheets[0].get("data", []):
            column = block.get("startColumn")
            for index, row in enumerate(block.get("rowData", []), block.get("startRow", 0)):
                cells = row.get("values", [])
                if not cells:
                    continue
                cell = cells[0]
                value = cell.get("userEnteredValue", {}).get("stringValue", "")
                if column == 1 and value.strip() == "Текущий баланс":
                    balance_rows.append(index)
                note = cell.get("note", "")
                if column == 7 and note.startswith("space-budget:"):
                    if note in existing:
                        raise ValueError("duplicate bot row identity in journal")
                    existing[note] = (index, value)

        published_cases = {
            note.split(":", 2)[1] for note, (_, status) in existing.items() if status == "Факт"
        }
        pending: dict[str, list[dict[str, Any]]] = {}
        statuses: dict[str, str] = {}
        factual_cases = {row.case_id for row in report.factual_rows}
        for row in (*report.planned_rows, *report.factual_rows):
            note = payment_row_note(
                row.case_id, row.position, row.amount, row.target_month, row.purpose
            )
            statuses[note] = row.status
            if note not in existing and row.case_id not in published_cases:
                cells = [
                    {
                        "userEnteredValue": {
                            "stringValue" if isinstance(value, str) else "numberValue": value
                        }
                    }
                    for value in row.cells()
                ]
                cells[7]["note"] = note
                pending[note] = cells

        operations: list[dict[str, Any]] = []
        for note, (index, previous) in existing.items():
            if previous != "План":
                continue
            case_id = note.split(":", 2)[1]
            status = statuses.get(note)
            if status is None and case_id in report.rejected_cases | factual_cases:
                status = "Не подтверждено"
            if status and status != previous:
                operations.append(
                    {
                        "updateCells": {
                            "start": {
                                "sheetId": self._sheet_id,
                                "rowIndex": index,
                                "columnIndex": 7,
                            },
                            "rows": [{"values": [{"userEnteredValue": {"stringValue": status}}]}],
                            "fields": "userEnteredValue",
                        }
                    }
                )
        if pending:
            if len(balance_rows) != 1 or balance_rows[0] < 2:
                raise ValueError("journal must have exactly one balance row below the header")
            first_row = balance_rows[0]
            operations.extend(
                [
                    {
                        "insertDimension": {
                            "range": {
                                "sheetId": self._sheet_id,
                                "dimension": "ROWS",
                                "startIndex": first_row,
                                "endIndex": first_row + len(pending),
                            },
                            "inheritFromBefore": True,
                        }
                    },
                    {
                        "updateCells": {
                            "start": {
                                "sheetId": self._sheet_id,
                                "rowIndex": first_row,
                                "columnIndex": 0,
                            },
                            "rows": [{"values": cells} for cells in pending.values()],
                            "fields": "userEnteredValue,note",
                        }
                    },
                ]
            )
        if operations:
            self._post(self._request(":batchUpdate", {"requests": operations}))


def _read_journal_values(request: Request) -> dict[str, Any]:
    with urlopen(request, timeout=30) as response:
        return dict(json.load(response, parse_float=Decimal))


class GoogleSheetsJournalReader:
    def __init__(
        self,
        spreadsheet_id: str,
        access_token: Callable[[], str],
        *,
        read: Callable[[Request], dict[str, Any]] = _read_journal_values,
    ) -> None:
        journal_range = quote("'Движения ДС'!A:I", safe="")
        self._base_url = (
            f"https://sheets.googleapis.com/v4/spreadsheets/{quote(spreadsheet_id, safe='')}"
        )
        self._url = f"{self._base_url}/values/{journal_range}?valueRenderOption=UNFORMATTED_VALUE"
        self._access_token = access_token
        self._read = read

    def _publication_data(self, *columns: str) -> dict[str, Any]:
        regions = (f"'Движения ДС'!{column}" for column in columns)
        ranges = "&".join(f"ranges={quote(region, safe='')}" for region in regions)
        fields = "sheets(data(startColumn,rowData(values(effectiveValue,note))))"
        return self._read(
            Request(
                f"{self._base_url}?{ranges}&fields={quote(fields, safe='')}",
                headers={"Authorization": f"Bearer {self._access_token()}"},
            )
        )

    @staticmethod
    def _factual_notes(data: dict[str, Any]) -> frozenset[str]:
        notes: set[str] = set()
        for sheet in data.get("sheets", []):
            for block in sheet.get("data", []):
                if block.get("startColumn") != 7:
                    continue
                for row in block.get("rowData", []):
                    cells = row.get("values", [])
                    if cells and cells[0].get("effectiveValue", {}).get("stringValue") == "Факт":
                        notes.add(cells[0].get("note", ""))
        return frozenset(notes)

    def published_payments(self) -> tuple[frozenset[str], Decimal]:
        data = self._publication_data("B:D", "H:H")
        balances: list[Decimal] = []
        for sheet in data.get("sheets", []):
            for block in sheet.get("data", []):
                for row in block.get("rowData", []):
                    cells = row.get("values", [])
                    if (
                        block.get("startColumn") == 1
                        and len(cells) >= 3
                        and cells[0].get("effectiveValue", {}).get("stringValue")
                        == "Текущий баланс"
                    ):
                        amount = cells[2].get("effectiveValue", {}).get("numberValue")
                        if amount is not None:
                            balances.append(Decimal(str(amount)))
        if len(balances) != 1 or not balances[0].is_finite():
            raise ValueError("journal balance is unavailable")
        return self._factual_notes(data), balances[0]

    def has_factual_payment(self, payment: Payment) -> bool:
        expected = {
            payment_row_note(payment.id, position, line.amount, line.period, line.purpose)
            for position, line in enumerate(payment.factual_lines)
            if line.period is not None
        }
        if not expected:
            return False
        return expected.issubset(self._factual_notes(self._publication_data("H:H")))

    def load(self) -> JournalSnapshot:
        data = self._read(
            Request(self._url, headers={"Authorization": f"Bearer {self._access_token()}"})
        )
        transactions = []
        balances = []
        for raw in data.get("values", []):
            values = (raw + [""] * len(_COLUMNS))[: len(_COLUMNS)]
            amount, signed = values[3:5]
            cells = tuple(float(value) if isinstance(value, Decimal) else value for value in values)
            if cells[1] == "Текущий баланс":
                balances.append(cells[3])
            elif cells[2] in {"Приход", "Расход"}:
                transactions.append(
                    JournalTransaction(
                        _journal_date(cells[0]),
                        cells,
                        amount if isinstance(amount, Decimal) else None,
                        signed if isinstance(signed, Decimal) else None,
                    )
                )
        if len(balances) != 1 or type(balances[0]) not in (int, float):
            raise ValueError("journal balance is unavailable")
        # Reverse first so entries appended later appear first when dates tie.
        transactions.reverse()
        transactions.sort(key=lambda transaction: transaction.date, reverse=True)
        return JournalSnapshot(balances[0], tuple(transactions))


def _journal_date(value: object) -> date:
    if type(value) in (int, float):
        return date(1899, 12, 30) + timedelta(days=int(cast(int | float, value)))
    if isinstance(value, str):
        for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(value, pattern).date()
            except ValueError:
                continue
    raise ValueError("journal transaction date is invalid")
