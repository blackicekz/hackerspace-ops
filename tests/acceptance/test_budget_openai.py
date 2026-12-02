import json
import unittest

from hackerspace_agent.adapters.budget_openai import OpenAIBudget
from hackerspace_agent.budget_loop import Call, Exchange, Json, Outcome, Reply, Request, ToolResult


class OpenAIBudgetTest(unittest.IsolatedAsyncioTestCase):
    async def test_tool_round_trip_without_provider_conversation(self) -> None:
        requests: list[dict[str, Json]] = []

        def post(api_key: str, payload: dict[str, Json]) -> dict[str, Json]:
            requests.append(payload)
            if len(requests) == 1:
                return {
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "name": "record_claim",
                            "call_id": "claim-1",
                            "arguments": '{"amount":60000}',
                        }
                    ],
                }
            return {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "За какой месяц?"}],
                    }
                ],
            }

        model = OpenAIBudget("test-key", "test-model", post=post)
        request = Request("Перевёл 60 тысяч")
        call = await model.next_action(request, {}, (), ())
        assert isinstance(call, Call)
        result = await model.next_action(
            request, {}, (), (Exchange(call, ToolResult(Outcome.CLARIFY, {"field": "period"})),)
        )
        self.assertEqual(Reply("За какой месяц?"), result)
        for sent in requests:
            self.assertIs(False, sent["store"])
            self.assertNotIn("previous_response_id", sent)
        self.assertIn("function_call_output", json.dumps(requests[1]["input"]))

    async def test_pdf_includes_file_type_and_preserves_null_fields(self) -> None:
        def post(api_key: str, payload: dict[str, Json]) -> dict[str, Json]:
            self.assertIn("data:application/pdf;base64,", json.dumps(payload["input"]))
            return {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": '{"recipient":null}'}],
                    }
                ],
            }

        model = OpenAIBudget("test-key", "test-model", post=post)
        self.assertEqual({"recipient": None}, await model.extract(b"%PDF-test", "application/pdf"))
