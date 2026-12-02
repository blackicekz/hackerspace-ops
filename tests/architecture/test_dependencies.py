import ast
import importlib.util
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

LAYERS = ("domain", "application", "adapters", "infrastructure")
ALLOWED = {
    "domain": {"domain"},
    "application": {"domain", "application"},
    "adapters": {"domain", "application", "adapters"},
    "infrastructure": set(LAYERS),
}


class ArchitectureDependenciesTest(unittest.TestCase):
    def test_backend_dependencies_point_inward(self) -> None:
        violations = backend_violations(Path("projects/backend/src/hackerspace_backend"))
        self.assertEqual([], violations, "\n".join(violations))

    def test_backend_rejects_imports_from_the_package_root(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            adapters = root / "adapters"
            adapters.mkdir()
            probe = adapters / "probe.py"
            for source in (
                "from .. import infrastructure as wiring",
                "from hackerspace_backend import infrastructure",
            ):
                with self.subTest(source=source):
                    probe.write_text(source, encoding="utf-8")
                    self.assertEqual(
                        [f"{probe}: adapters must not import infrastructure"],
                        backend_violations(root),
                    )
            probe.write_text("from .. import domain", encoding="utf-8")
            self.assertEqual([], backend_violations(root))

    def test_agent_does_not_import_backend_internals(self) -> None:
        root = Path("projects/agent/src/hackerspace_agent")
        for path in root.rglob("*.py"):
            if "infrastructure" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertFalse(
                        (node.module or "").startswith("hackerspace_backend"), str(path)
                    )
                elif isinstance(node, ast.Import):
                    for item in node.names:
                        self.assertFalse(item.name.startswith("hackerspace_backend"), str(path))


def backend_violations(root: Path) -> list[str]:
    violations = []
    for path in root.rglob("*.py"):
        layer = path.relative_to(root).parts[0]
        if layer not in LAYERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                package_parts = ["hackerspace_backend", *path.relative_to(root).parts[:-1]]
                module = node.module or ""
                if node.level:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, ".".join(package_parts)
                    )
                modules = (
                    [f"{module}.{item.name}" for item in node.names]
                    if module == "hackerspace_backend"
                    else [module]
                )
            else:
                continue
            for module in modules:
                parts = module.split(".")
                if parts[0] == "hackerspace_agent":
                    violations.append(f"{path}: backend must not import agent")
                elif len(parts) > 1 and parts[0] == "hackerspace_backend":
                    if parts[1] in LAYERS and parts[1] not in ALLOWED[layer]:
                        violations.append(f"{path}: {layer} must not import {parts[1]}")
                elif (
                    layer in {"domain", "application"}
                    and parts[0]
                    and parts[0] not in sys.stdlib_module_names
                ):
                    violations.append(f"{path}: core must not import {module}")
    return violations
