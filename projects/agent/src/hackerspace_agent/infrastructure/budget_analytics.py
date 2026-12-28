import asyncio
import logging
from datetime import date
from threading import Lock

from hackerspace_backend.adapters.journal_chart import ChartMeasure, render_chart
from hackerspace_backend.application.budget import Budget, BudgetTurn
from hackerspace_backend.application.journal_report import (
    DateAxis,
    ReportAmounts,
    ReportGroup,
    ReportQuery,
    format_kzt,
)

from hackerspace_agent.budget_arguments import validate_arguments
from hackerspace_agent.budget_loop import Call, Json, Outcome, Tool, ToolResult
from hackerspace_agent.budget_trace import trace

MAX_CHART_GROUPS = 370
_MAX_GROUPS_FOR_MODEL = 24

REPORT_TOOL = Tool(
    "report_journal",
    "Calculate authoritative financial totals or a chart. Dates are ISO YYYY-MM-DD, "
    "end exclusive. paid_on is the actual journal date; target_month requires whole months. "
    "Use purpose for the exact journal category, expense_article to group expenses by article, "
    "or resident with residents=[@handle, ...] to compare credited contributions. "
    "Without purpose or purposes, resident reports count only credited Взнос rows. "
    "Other groupings do not apply a default category filter. "
    "For donations by a handle, use group=resident and purpose=Донат. Pass purposes to combine "
    "multiple incoming categories. The breakdown contains only matching resident/category pairs; "
    "unmatched requested residents have zero totals in groups only. "
    "On target_month, unknown_period_rows counts otherwise eligible rows excluded because "
    "their target month cannot be mapped; no individual rows are returned. "
    "For the highest credited contributors use resident with top=3 or top=5 "
    "and omit residents. Pass chart_measure only if the user asks for a chart.",
    {
        "type": "object",
        "properties": {
            "start": {"type": "string", "minLength": 1},
            "end": {"type": "string", "minLength": 1},
            "axis": {"enum": [item.value for item in DateAxis], "type": "string"},
            "status": {"enum": ["Факт", "План"], "type": "string"},
            "purpose": {"type": "string", "minLength": 1},
            "group": {"enum": [item.value for item in ReportGroup], "type": "string"},
            "residents": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 20,
            },
            "purposes": {
                "type": "array",
                "items": {"enum": ["Взнос", "Донат", "Спонсор", "D&D"], "type": "string"},
                "minItems": 1,
                "maxItems": 4,
            },
            "top": {"type": "integer", "enum": [3, 5]},
            "chart_measure": {"enum": [item.value for item in ChartMeasure], "type": "string"},
        },
        "required": ["start", "end", "axis"],
        "additionalProperties": False,
    },
)


def _string(args: dict[str, Json], key: str, default: str = "") -> str:
    value = args.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be text")
    return value


def _amounts(value: ReportAmounts) -> dict[str, Json]:
    return {
        "income_minor": value.income_minor,
        "expense_minor": value.expense_minor,
        "net_minor": value.net_minor,
        "count": value.count,
        "income_kzt": format_kzt(value.income_minor),
        "expense_kzt": format_kzt(value.expense_minor),
        "net_kzt": format_kzt(value.net_minor),
    }


class BudgetAnalytics:
    def __init__(self) -> None:
        self._slot = Lock()

    def new_turn(self) -> "AnalyticsTurn":
        return AnalyticsTurn(self._slot)


class AnalyticsTurn:
    def __init__(self, slot: Lock) -> None:
        self._slot = slot
        self.photo: bytes | None = None
        self._completed = False

    async def execute(self, budget: Budget, turn: BudgetTurn, call: Call) -> ToolResult:
        if invalid := validate_arguments(call, (REPORT_TOOL,)):
            return invalid
        args = call.arguments
        try:
            residents = args.get("residents", [])
            if not isinstance(residents, list) or not all(
                isinstance(name, str) for name in residents
            ):
                raise ValueError("residents must be a list of Telegram handles")
            purposes = args.get("purposes", [])
            if not isinstance(purposes, list) or not all(
                isinstance(purpose, str) for purpose in purposes
            ):
                raise ValueError("purposes must be a list of journal categories")
            top = args.get("top")
            if top is not None and type(top) is not int:
                raise ValueError("choose top 3 or top 5")
            query = ReportQuery(
                date.fromisoformat(_string(args, "start")),
                date.fromisoformat(_string(args, "end")),
                DateAxis(_string(args, "axis")),
                _string(args, "status", "Факт"),
                _string(args, "purpose") if "purpose" in args else None,
                ReportGroup(_string(args, "group", "total")),
                tuple(name for name in residents if isinstance(name, str)),
                top,
                tuple(purpose for purpose in purposes if isinstance(purpose, str)),
            )
            chart = _string(args, "chart_measure")
            measure = ChartMeasure(chart) if chart else None
            if self._completed:
                return ToolResult(Outcome.CLARIFY, {"reason": "use_the_completed_report"})
            budget.require_statistics_access(turn)
        except ValueError as error:
            trace("journal.report_invalid_arguments", level=logging.WARNING, error=error)
            return ToolResult(Outcome.CLARIFY, {"reason": str(error)})
        except PermissionError:
            return ToolResult(Outcome.FORBIDDEN, {})

        def compute() -> tuple[ToolResult, bytes | None]:
            if not self._slot.acquire(blocking=False):
                trace("journal.report_busy", level=logging.WARNING)
                return ToolResult(Outcome.CLARIFY, {"reason": "analytics_busy_retry_later"}), None
            try:
                trace("journal.report_start", chart_requested=int(measure is not None))
                report = budget.journal_report(turn, query)
                chart_status = "not_requested"
                photo = None
                if measure is not None:
                    if not report.total.count:
                        chart_status = "empty"
                    elif len(report.groups) > MAX_CHART_GROUPS:
                        chart_status = "too_many_groups"
                    else:
                        try:
                            photo = render_chart(report, measure)
                            chart_status = "ready"
                        except (OSError, ValueError) as error:
                            trace("journal.chart_error", level=logging.WARNING, error=error)
                            chart_status = "unavailable"
                data: dict[str, Json] = {
                    "start": query.start.isoformat(),
                    "end_exclusive": query.end.isoformat(),
                    "axis": query.axis,
                    "status": query.status,
                    "purpose": (
                        query.resident_purposes[0]
                        if query.group is ReportGroup.RESIDENT and len(query.resident_purposes) == 1
                        else query.purpose
                    ),
                    "group": query.group,
                    "purposes": list(query.resident_purposes)
                    if query.group is ReportGroup.RESIDENT
                    else [],
                    "by_resident_purpose": [
                        {"label": label, "purpose": purpose, **_amounts(amounts)}
                        for label, purpose, amounts in report.by_resident_purpose
                    ],
                    "unit": "tiyn; 100 tiyn = 1 KZT",
                    "totals": _amounts(report.total),
                    "groups": [
                        {"label": label, **_amounts(amounts)}
                        for label, amounts in report.groups[:_MAX_GROUPS_FOR_MODEL]
                    ],
                    "group_count": len(report.groups),
                    "chart_group_limit": MAX_CHART_GROUPS,
                    "unknown_period_rows": report.unknown_period_rows,
                    "chart": chart_status,
                }
                trace(
                    "journal.report_ready",
                    rows=report.total.count,
                    groups=len(report.groups),
                    chart=chart_status,
                )
                return ToolResult(Outcome.OK, data), photo
            except PermissionError:
                return ToolResult(Outcome.FORBIDDEN, {}), None
            except (OSError, ValueError, KeyError) as error:
                trace("journal.report_error", level=logging.WARNING, error=error)
                return ToolResult(Outcome.CLARIFY, {"reason": "journal_report_unavailable"}), None
            finally:
                self._slot.release()

        result, self.photo = await asyncio.to_thread(compute)
        self._completed = (
            result.outcome is Outcome.OK and result.data.get("chart") != "too_many_groups"
        )
        return result
