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


def monthly_contribution_tool(*, allow_names: bool) -> Tool:
    return Tool(
        "read_monthly_contributions",
        "Count distinct journal names with a positive net confirmed contribution "
        "for a target month.",
        {
            "type": "object",
            "properties": {
                "month": {"type": "string", "description": "YYYY-MM"},
                **({"include_names": {"type": "boolean"}} if allow_names else {}),
            },
            "required": ["month"],
            "additionalProperties": False,
        },
    )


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


def monthly_contributions(
    budget: Budget, turn: BudgetTurn, call: Call, *, allow_names: bool
) -> ToolResult:
    month = call.arguments.get("month")
    include_names = call.arguments.get("include_names", False) if allow_names else False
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
