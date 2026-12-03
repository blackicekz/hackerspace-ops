import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from hackerspace_agent.adapters.budget_codex import CodexBudget
from hackerspace_agent.budget_loop import Call, Exchange, Outcome, Reply, Request, ToolResult


class BudgetCodexTest(unittest.IsolatedAsyncioTestCase):
    async def test_actions_use_ephemeral_oauth_calls_and_forward_tool_results(self) -> None:
        replies = iter(
            (
                {"kind": "call", "tool": "record_claim", "arguments_json": '{"amount": 60000}'},
                {"kind": "reply", "reply": "Уточните назначение платежа."},
            )
        )
        with patch("hackerspace_agent.adapters.budget_codex.subprocess.run") as run:

            def invoke(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                self.assertIn("--ephemeral", args)
                self.assertIn('forced_login_method="chatgpt"', args)
                self.assertNotIn("OPENAI_API_KEY", str(kwargs["env"]))
                output = Path(args[args.index("--output-last-message") + 1])
                output.write_text(json.dumps(next(replies)), encoding="utf-8")
                return subprocess.CompletedProcess(args, 0)

            run.side_effect = invoke
            provider = CodexBudget()
            request = Request("Синтетическое сообщение")
            action = await provider.next_action(request, {}, (), ())
            self.assertEqual(Call("record_claim", {"amount": 60_000}, "codex-0"), action)
            assert isinstance(action, Call)
            final = await provider.next_action(
                request, {}, (), (Exchange(action, ToolResult(Outcome.CLARIFY, {})),)
            )
            self.assertEqual(Reply("Уточните назначение платежа."), final)
            self.assertIn("clarify", run.call_args.kwargs["input"])
