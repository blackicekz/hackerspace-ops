import re
import unittest
from pathlib import Path

from hackerspace_agent.budget_loop import Json
from hackerspace_agent.infrastructure.budget_analytics import REPORT_TOOL
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS
from hackerspace_agent.infrastructure.budget_cli import CLI_TOOLS
from hackerspace_agent.infrastructure.budget_group import GROUP_TOOLS

_CONTRACT = Path(__file__).resolve().parents[2] / "specs/features/space-budget/AGENT-TOOLS.md"


class BudgetToolContractTest(unittest.TestCase):
    def assert_supported_schema(self, schema: dict[str, Json]) -> None:
        self.assertLessEqual(
            schema.keys(),
            {
                "type",
                "description",
                "properties",
                "required",
                "additionalProperties",
                "items",
                "enum",
                "minimum",
                "maximum",
                "minItems",
                "maxItems",
                "minLength",
            },
        )
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for child in properties.values():
                assert isinstance(child, dict)
                self.assert_supported_schema(child)
        items = schema.get("items")
        if isinstance(items, dict):
            self.assert_supported_schema(items)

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

        runtimes = (
            (BUDGET_TOOLS, {"private", "both", "telegram-both"}),
            (GROUP_TOOLS, {"group", "both", "telegram-both"}),
            (CLI_TOOLS, {"private", "both"}),
            ((REPORT_TOOL,), {"analytics"}),
        )
        expected_names: set[str] = set()
        for tools, scopes in runtimes:
            names = {tool.name for tool in tools}
            self.assertEqual(len(tools), len(names))
            self.assertEqual(names, {name for name, fields in rows.items() if fields[0] in scopes})
            expected_names |= names
        self.assertEqual(expected_names, set(rows))
        for tool_name in (
            "record_claim",
            "record_cash_claim",
            "record_allocation",
            "confirm_receipt",
            "confirm_receipts",
            "record_known_receipt",
        ):
            self.assertIn("#telegram-receipt-side-effects-and-retries", rows[tool_name][3])
        for tool in (*BUDGET_TOOLS, *GROUP_TOOLS, *CLI_TOOLS, REPORT_TOOL):
            with self.subTest(tool=tool.name):
                scope, kind, arguments, result, repeat = rows[tool.name]
                self.assertIn(kind, {"read", "bind", "write"})
                if scope != "private":
                    self.assertEqual("read", kind)
                self.assertIs(tool.parameters.get("additionalProperties"), False)
                self.assert_supported_schema(tool.parameters)
                properties = tool.parameters["properties"]
                assert isinstance(properties, dict)
                documented = set(re.findall(r"`([a-z_][a-z_0-9]*)`", arguments))
                self.assertEqual(set(), properties.keys() - documented, "undocumented arguments")
                self.assertTrue(arguments and result and repeat)
