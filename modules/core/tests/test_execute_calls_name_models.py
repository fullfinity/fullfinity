# SPDX-License-Identifier: Apache-2.0
"""A client call to `/api/execute/<Model>/<method>` names a MODEL, never an extension's class.

An `__inherit__` extension has no name of its own: the endpoint resolves `<Model>` through the
model registry, so `/api/execute/WebsitePageSection/render_preview` answered 500 on every call —
the page builder's live preview of a section's settings, and later its Reset to defaults. The
client caught the error and carried on, so nothing on screen said a request had failed; it
showed only in the server log. The class name looks right (the class exists, and its methods
are where the call lands), which is how it was written twice.

Run: ./fullfinity-server -c config.yaml test --module core -k execute_calls_name_models
"""

import ast
import pathlib
import re

from fullfinity.engine.testing import TestCase

_CALL = re.compile(r"/api/execute/([A-Z]\w*)/")


_ROOT = pathlib.Path(__file__).resolve().parents[4]
_MODULE_BASES = ("fullfinity/modules", "fullfinity/enterprise", "custom")


def _extension_classes() -> dict:
    """{class name: the model it extends} for every `__inherit__ = "X"` class in the tree, read
    from source so the answer does not depend on which modules this test run installed."""
    found = {}
    for base in _MODULE_BASES:
        for path in (_ROOT / base).glob("*/models/*.py"):
            try:
                tree = ast.parse(path.read_text())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                for stmt in node.body:
                    if (isinstance(stmt, ast.Assign) and any(
                            isinstance(t, ast.Name) and t.id == "__inherit__" for t in stmt.targets)
                            and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)
                            and stmt.value.value != node.name):
                        found[node.name] = stmt.value.value
    return found


def _sources():
    root = _ROOT
    yield from (root / "app" / "src").rglob("*.js*")
    for base in (root / "fullfinity" / "modules", root / "fullfinity" / "enterprise", root / "custom"):
        yield from base.glob("*/static/**/*.js")


class TestExecuteCallsNameModels(TestCase):
    def test_no_call_names_an_extension_class(self):
        extensions = _extension_classes()
        self.assertIn("WebsitePageSection", extensions, "the extension scan found nothing it should")
        offenders, seen = [], 0
        for path in _sources():
            if "node_modules" in path.parts:
                continue
            for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                for name in _CALL.findall(line):
                    seen += 1
                    if name in extensions:
                        offenders.append(f"{path.name}:{number}: {name} — call {extensions[name]}")
        self.assertGreater(seen, 10, "too few execute calls found — the scan is passing vacuously")
        self.assertEqual(offenders, [], "\n  ".join(["an execute call names an extension class:"] + offenders))
