import re
import unittest
from pathlib import Path

from hackerspace_agent.infrastructure.budget_analytics import REPORT_TOOL
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS
from hackerspace_agent.infrastructure.budget_group import GROUP_TOOLS

_CONTRACT = Path(__file__).resolve().parents[2] / "specs/features/space-budget/AGENT-TOOLS.md"


class BudgetToolContractTest(unittest.TestCase):
    def test_registered_tools_have_complete_contract_rows_with_the_correct_exposure(self) -> None:
        rows: dict[str, list[str]] = {}
        for line in _CONTRACT.read_text(encoding="utf-8").splitlines():
            if not line.startswith("| `"):
                continue
            columns = [part.strip() for part in line.strip("|").split("|")]
            self.assertEqual(6, len(columns), line)
            name = columns[0].strip("`")
            self.assertNotIn(name, rows, "duplicate tool contract")
            rows[name] = columns[1:]

        private = {tool.name for tool in BUDGET_TOOLS}
        group = {tool.name for tool in GROUP_TOOLS}
        self.assertEqual(len(BUDGET_TOOLS), len(private))
        self.assertEqual(len(GROUP_TOOLS), len(group))
        self.assertNotIn(REPORT_TOOL.name, private | group)
        self.assertEqual(set(rows), private | group | {REPORT_TOOL.name})
        for tool in (*BUDGET_TOOLS, *GROUP_TOOLS, REPORT_TOOL):
            with self.subTest(tool=tool.name):
                scope, kind, arguments, result, repeat = rows[tool.name]
                expected = (
                    "analytics"
                    if tool == REPORT_TOOL
                    else "both"
                    if tool.name in private & group
                    else "group"
                    if tool.name in group
                    else "private"
                )
                self.assertEqual(expected, scope)
                self.assertIn(kind, {"read", "bind", "write"})
                if scope != "private":
                    self.assertEqual("read", kind)
                properties = tool.parameters["properties"]
                assert isinstance(properties, dict)
                documented = set(re.findall(r"`([a-z_][a-z_0-9]*)`", arguments))
                self.assertEqual(set(), properties.keys() - documented, "undocumented arguments")
                self.assertTrue(arguments and result and repeat)
