import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request as HttpRequest

from hackerspace_agent.adapters.budget_codex import CodexBudget
from hackerspace_agent.budget_loop import Call, Exchange, Outcome, Reply, Request, ToolResult
from hackerspace_backend.adapters.codex_oauth import CodexOAuth


class BudgetCodexTest(unittest.IsolatedAsyncioTestCase):
    async def test_actions_use_oauth_stream_and_forward_tool_results(self) -> None:
        replies = iter(
            (
                {"kind": "call", "tool": "record_claim", "arguments_json": '{"amount":60000}'},
                {"kind": "reply", "reply": "Уточните назначение платежа."},
            )
        )
        requests: list[HttpRequest] = []

        def open_request(request: HttpRequest, *, timeout: int) -> io.BytesIO:
            requests.append(request)
            if request.full_url.endswith("/oauth/token"):
                return io.BytesIO(
                    b'{"access_token":"new-access","refresh_token":"new-refresh","expires_in":3600}'
                )
            event = {
                "type": "response.completed",
                "response": {
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": json.dumps(next(replies))}],
                        }
                    ]
                },
            }
            return io.BytesIO(b"data: " + json.dumps(event).encode() + b"\n\n")

        with TemporaryDirectory() as directory:
            cache = Path(directory) / "oauth.json"
            cache.write_text(
                json.dumps(
                    {
                        "access": "old-access",
                        "refresh": "old-refresh",
                        "expires": 1,
                        "account_id": "test-account",
                    }
                )
            )
            provider = CodexBudget(
                "test-model", CodexOAuth(cache, "test-account", open_request=open_request).respond
            )
            request = Request("Синтетическое сообщение")
            action = await provider.next_action(request, {}, (), ())
            self.assertEqual(Call("record_claim", {"amount": 60_000}, "codex-0"), action)
            assert isinstance(action, Call)
            final = await provider.next_action(
                request, {}, (), (Exchange(action, ToolResult(Outcome.CLARIFY, {})),)
            )
            self.assertEqual(Reply("Уточните назначение платежа."), final)
            self.assertEqual(3, len(requests))
            self.assertEqual("Bearer new-access", requests[-1].get_header("Authorization"))
            self.assertEqual("test-account", requests[-1].get_header("Chatgpt-account-id"))
            self.assertIn("clarify", str(requests[-1].data))
            self.assertEqual("new-refresh", json.loads(cache.read_text())["refresh"])
