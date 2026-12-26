import logging

from hackerspace_backend.application.budget import Budget, BudgetTurn, InabilityReason

from hackerspace_agent.budget_arguments import reject_undeclared_arguments
from hackerspace_agent.budget_loop import Call, Json, Outcome, Tool, ToolResult
from hackerspace_agent.budget_trace import trace
from hackerspace_agent.infrastructure.budget_analytics import AnalyticsTurn
from hackerspace_agent.infrastructure.budget_statistics import (
    JOURNAL_TOOL,
    MONTHLY_CONTRIBUTIONS_TOOL,
    RESIDENT_COUNT_TOOL,
    MemberCount,
    monthly_contributions,
    read_journal,
    resident_count,
)
from hackerspace_agent.resources import RESOURCES_SCREEN

_GROUP_ARGUMENTS: dict[str, Json] = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}
GROUP_TOOLS = (
    RESIDENT_COUNT_TOOL,
    MONTHLY_CONTRIBUTIONS_TOOL,
    JOURNAL_TOOL,
    Tool("show_resources", "Read public resources and contact links.", _GROUP_ARGUMENTS),
    Tool("read_balance", "Read the aggregate balance of the hackerspace.", _GROUP_ARGUMENTS),
)


class GroupBudgetBridge:
    """Expose only read operations to a resident group turn."""

    def __init__(
        self,
        budget: Budget,
        turn: BudgetTurn,
        private_chat_url: str,
        *,
        member_count: MemberCount | None = None,
        last_contribution_month: str | None = None,
        analytics: AnalyticsTurn | None = None,
        recent_chat: dict[str, Json] | None = None,
    ) -> None:
        self._budget = budget
        self._turn = turn
        self._private_chat_url = private_chat_url
        self._member_count = member_count
        self._last_contribution_month = last_contribution_month
        self._analytics = analytics
        self._recent_chat = recent_chat

    async def read_context(self) -> dict[str, Json]:
        return {
            "scope": "resident_group",
            "recent_chat": self._recent_chat,
            "private_chat_url": self._private_chat_url,
            "last_contribution_summary_month": self._last_contribution_month,
            "today": self._turn.local_date.isoformat() if self._turn.local_date else None,
        }

    async def execute(self, call: Call) -> ToolResult:
        if invalid := reject_undeclared_arguments(call, GROUP_TOOLS):
            return invalid
        if call.name == "report_journal" and self._analytics is not None:
            return await self._analytics.execute(self._budget, self._turn, call)
        if call.name == "read_resident_count":
            return await resident_count(self._budget, self._turn, self._member_count)
        if call.name == "read_monthly_contributions":
            return monthly_contributions(self._budget, self._turn, call)
        if call.name == "read_journal":
            return read_journal(self._budget, self._turn, call)
        if call.name == "show_resources":
            return ToolResult(Outcome.OK, {"directory": RESOURCES_SCREEN})
        if call.name == "read_balance":
            try:
                snapshot = self._budget.recent_transactions(self._turn, count=1)
            except PermissionError:
                return ToolResult(Outcome.FORBIDDEN, {})
            except (OSError, ValueError) as error:
                trace("backend.group_balance_error", level=logging.ERROR, error=error)
                return ToolResult(Outcome.FAILED, {})
            return ToolResult(Outcome.OK, {"balance_kzt": snapshot.balance})
        return ToolResult(Outcome.UNSUPPORTED, {})

    async def report_inability(self, reason: Outcome) -> None:
        self._budget.report_inability(self._turn, InabilityReason(reason.value))
