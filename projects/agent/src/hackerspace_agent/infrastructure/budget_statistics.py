import logging
from collections.abc import Awaitable, Callable
from datetime import date

from hackerspace_backend.application.budget import Budget, BudgetTurn

from hackerspace_agent.budget_loop import Call, Outcome, Tool, ToolResult
from hackerspace_agent.budget_trace import trace

type MemberCount = Callable[[], Awaitable[int]]

RESIDENT_COUNT_TOOL = Tool(
    "read_resident_count",
    "Read current membership of the configured Telegram resident chat.",
    {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
)


MONTHLY_CONTRIBUTIONS_TOOL = Tool(
    "read_monthly_contributions",
    "Count distinct journal names with a positive net confirmed contribution for a target month. "
    "Anonymous matching rows prevent a reliable count even when names are not requested. "
    "Set include_names=true when the user asks who paid. "
    "names_available means the list was included.",
    {
        "type": "object",
        "properties": {
            "month": {"type": "string", "description": "YYYY-MM"},
            "include_names": {"type": "boolean"},
        },
        "required": ["month"],
        "additionalProperties": False,
    },
)
JOURNAL_TOOL = Tool(
    "read_journal",
    "Read the overall journal balance and transaction rows. Default: latest twenty. "
    "With month=YYYY-MM (actual date), matching_count counts all matches; count limits the "
    "returned rows (default 200). Without month, matching_count is null. "
    "Use last_30_days=true alone for all rows in the 30 calendar days up to and including today.",
    {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 1, "maximum": 200},
            "last_30_days": {"type": "boolean"},
            "month": {"type": "string", "description": "YYYY-MM, actual transaction date"},
        },
        "required": [],
        "additionalProperties": False,
    },
)


def read_journal(budget: Budget, turn: BudgetTurn, call: Call) -> ToolResult:
    count = call.arguments.get("count")
    recent = call.arguments.get("last_30_days", False)
    month = call.arguments.get("month")
    if count is not None and (isinstance(count, bool) or not isinstance(count, int)):
        return ToolResult(Outcome.CLARIFY, {"reason": "specify_an_integer_count"})
    if not isinstance(recent, bool) or (month is not None and not isinstance(month, str)):
        return ToolResult(Outcome.CLARIFY, {"reason": "specify_a_calendar_month_or_last_30_days"})
    try:
        target = date.fromisoformat(month + "-01") if month is not None else None
        report = budget.recent_transactions(turn, count=count, last_30_days=recent, month=target)
        return ToolResult(
            Outcome.OK,
            {
                "balance_kzt": report.balance,
                "month": month,
                "matching_count": report.matching_count,
                "transactions": [
                    {
                        "date": row.date.isoformat(),
                        "counterparty": row.cells[1],
                        "type": row.cells[2],
                        "amount_kzt": row.cells[3],
                        "period": row.cells[5],
                        "purpose": row.cells[6],
                        "status": row.cells[7],
                        "comment": row.cells[8],
                    }
                    for row in report.transactions
                ],
            },
        )
    except PermissionError:
        return ToolResult(Outcome.FORBIDDEN, {})
    except ValueError as error:
        return ToolResult(Outcome.CLARIFY, {"reason": str(error)})
    except OSError as error:
        trace("backend.journal_error", level=logging.ERROR, error=error)
        return ToolResult(Outcome.FAILED, {})


async def resident_count(
    budget: Budget, turn: BudgetTurn, member_count: MemberCount | None
) -> ToolResult:
    try:
        budget.require_statistics_access(turn)
        if member_count is None:
            raise OSError("Telegram membership count is unavailable")
        telegram_count = await member_count()
        if telegram_count < 1:
            raise OSError("Telegram membership count is invalid")
        return ToolResult(
            Outcome.OK,
            {"count": telegram_count - 1, "source": "resident_chat_excluding_this_bot"},
        )
    except PermissionError:
        return ToolResult(Outcome.FORBIDDEN, {})
    except OSError as error:
        trace("backend.resident_count_error", level=logging.ERROR, error=error)
        return ToolResult(Outcome.FAILED, {})


def monthly_contributions(budget: Budget, turn: BudgetTurn, call: Call) -> ToolResult:
    month = call.arguments.get("month")
    include_names = call.arguments.get("include_names", False)
    if not isinstance(month, str) or not isinstance(include_names, bool):
        return ToolResult(Outcome.CLARIFY, {"reason": "specify_month_as_year_and_month"})
    try:
        target = date.fromisoformat(month + "-01")
        count, names = budget.monthly_contributions(turn, target, include_names=include_names)
        return ToolResult(
            Outcome.OK,
            {
                "month": month,
                "count": count,
                "names": list(names) if names is not None else None,
                "names_available": names is not None,
                "source": "confirmed_contributions_by_journal_name",
            },
        )
    except PermissionError:
        return ToolResult(Outcome.FORBIDDEN, {})
    except ValueError as error:
        return ToolResult(Outcome.CLARIFY, {"reason": str(error)})
    except (OSError, KeyError) as error:
        trace("backend.contribution_summary_error", level=logging.ERROR, error=error)
        return ToolResult(Outcome.FAILED, {})
