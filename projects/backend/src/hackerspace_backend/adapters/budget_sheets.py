import json
from collections.abc import Callable
from urllib.parse import quote
from urllib.request import Request, urlopen

from hackerspace_backend.application.budget_reports import IncomingReport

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
