import unittest
from collections import deque
from unittest.mock import patch

from hackerspace_agent.budget_loop import (
    BudgetLoop,
    Call,
    Exchange,
    Json,
    ModelUnavailable,
    Outcome,
    Reply,
    Request,
    Tool,
    ToolResult,
    Unsupported,
)
from hackerspace_agent.budget_trace import correlate


class ScriptedModel:
    def __init__(self, *actions: Call | Reply | Unsupported) -> None:
        self.actions = deque(actions)
        self.contexts: list[dict[str, Json]] = []
        self.history_sizes: list[int] = []
        self.requests: list[Request] = []
        self.received_exchanges: list[tuple[Exchange, ...]] = []

    async def next_action(
        self,
        request: Request,
        context: dict[str, Json],
        tools: tuple[Tool, ...],
        exchanges: tuple[Exchange, ...],
    ) -> Call | Reply | Unsupported:
        self.requests.append(request)
        self.received_exchanges.append(exchanges)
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

    async def test_backend_results_reach_model_before_user_reply(self) -> None:
        for tool_result in (
            ToolResult(Outcome.OK, {"balance_kzt": 168775}),
            ToolResult(Outcome.CLARIFY, {"reason": "recipient_mismatch"}),
        ):
            with self.subTest(outcome=tool_result.outcome):
                backend = TestBackend(tool_result.outcome)
                call = Call("read_journal", {}, "journal")
                model = ScriptedModel(call, Reply("Ответ сформулирован агентом."))
                with patch.object(backend, "execute", return_value=tool_result):
                    result = await BudgetLoop(
                        model, (Tool("read_journal", "Read journal", {}),)
                    ).run(Request("Вопрос"), backend)
                self.assertEqual([(), (Exchange(call, tool_result),)], model.received_exchanges)
                self.assertEqual("Ответ сформулирован агентом.", result.reply)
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

    async def test_trace_distinguishes_unsupported_outcomes_without_logging_payloads(self) -> None:
        actions = (
            (Unsupported(), "model_declined"),
            (Call("private-unregistered-name", {}, "call-1"), "unknown_tool"),
            (Call("record_claim", {"memo": "private-memo"}, "call-2"), "backend_outcome"),
        )
        tools = (Tool("record_claim", "Record a receipt", {}),)
        for action, cause in actions:
            with self.subTest(cause=cause):
                backend = TestBackend(Outcome.UNSUPPORTED)
                with (
                    self.assertLogs("hackerspace_agent.budget") as logs,
                    correlate("telegram:123:19"),
                ):
                    result = await BudgetLoop(ScriptedModel(action), tools).run(
                        Request("private-text"), backend
                    )
                output = "\n".join(logs.output)
                self.assertEqual(Outcome.UNSUPPORTED, result.inability)
                self.assertIn(f"cause={cause}", output)
                self.assertTrue(all("source=telegram:123:19" in line for line in logs.output))
                self.assertNotIn("private-", output)

    async def test_model_error_log_keeps_exception_type_and_omits_message(self) -> None:
        class UnavailableModel(ScriptedModel):
            async def next_action(
                self,
                request: Request,
                context: dict[str, Json],
                tools: tuple[Tool, ...],
                exchanges: tuple[Exchange, ...],
            ) -> Call | Reply | Unsupported:
                raise ModelUnavailable("private-provider-error")

        with self.assertLogs("hackerspace_agent.budget", level="ERROR") as logs:
            result = await BudgetLoop(UnavailableModel(), ()).run(
                Request("test"), TestBackend(Outcome.OK)
            )
        output = "\n".join(logs.output)
        self.assertEqual(Outcome.FAILED, result.inability)
        self.assertIn("stage=model", output)
        self.assertIn("error_type=ModelUnavailable", output)
        self.assertIn("cause=model_unavailable", output)
        self.assertNotIn("private-provider-error", output)
