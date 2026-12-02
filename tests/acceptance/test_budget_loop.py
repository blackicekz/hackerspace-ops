import unittest
from collections import deque

from hackerspace_agent.budget_loop import (
    BudgetLoop,
    Call,
    Exchange,
    Json,
    Outcome,
    Reply,
    Request,
    Tool,
    ToolResult,
    Unsupported,
)


class ScriptedModel:
    def __init__(self, *actions: Call | Reply | Unsupported) -> None:
        self.actions = deque(actions)
        self.contexts: list[dict[str, Json]] = []
        self.history_sizes: list[int] = []

    async def next_action(
        self,
        request: Request,
        context: dict[str, Json],
        tools: tuple[Tool, ...],
        exchanges: tuple[Exchange, ...],
    ) -> Call | Reply | Unsupported:
        self.contexts.append(context)
        self.history_sizes.append(len(exchanges))
        return self.actions.popleft()


class TestBackend:
    def __init__(self, outcome: Outcome) -> None:
        self.outcome = outcome
        self.calls: list[Call] = []
        self.alerts: list[Outcome] = []

    async def read_context(self) -> dict[str, Json]:
        return {"case": "bound-case"}

    async def execute(self, call: Call) -> ToolResult:
        self.calls.append(call)
        return ToolResult(self.outcome, {})

    async def report_inability(self, reason: Outcome) -> None:
        self.alerts.append(reason)


class BudgetLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_clarification_preserves_history_only_inside_turn(self) -> None:
        call = Call("record_claim", {"amount": 60_000}, "call-1")
        model = ScriptedModel(call, Reply("Как разнести платёж?"), Reply("Спасибо."))
        backend = TestBackend(Outcome.CLARIFY)
        loop = BudgetLoop(model, (Tool("record_claim", "Record a receipt", {}),))
        first = await loop.run(Request("Квитанция"), backend)
        second = await loop.run(Request("За декабрь"), backend)

        self.assertEqual([0, 1, 0], model.history_sizes)
        self.assertEqual([{"case": "bound-case"}] * 3, model.contexts)
        self.assertEqual("Как разнести платёж?", first.reply)
        self.assertEqual((), second.exchanges)
        self.assertEqual([], backend.alerts)

    async def test_forbidden_tool_result_stops_the_model_and_reports_once(self) -> None:
        call = Call("confirm_receipt", {}, "call-1")
        model = ScriptedModel(call, Reply("Платёж подтверждён."))
        backend = TestBackend(Outcome.FORBIDDEN)
        loop = BudgetLoop(model, (Tool("confirm_receipt", "Confirm receipt", {}),))
        result = await loop.run(Request("Подтверди перевод"), backend)

        self.assertEqual(Outcome.FORBIDDEN, result.inability)
        self.assertEqual([Outcome.FORBIDDEN], backend.alerts)
        self.assertEqual([call], backend.calls)
        self.assertEqual([0], model.history_sizes)
