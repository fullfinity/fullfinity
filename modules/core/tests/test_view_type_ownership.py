# SPDX-License-Identifier: Apache-2.0
"""Guard: view types are owned exclusively by core.

The set of valid `UiView.type` values is a frontend rendering contract — every renderer
lives in the compiled ViewRenderer (React) or the portal renderer. So all view types are
declared once, in core's base `UiView.type` Selection (`modules/core/models/ui_view.py`);
no module may add its own via `_selection_add` on UiView.type. A bespoke, one-off screen
is a Client action (`type: Client` + `client_action:`), never a new view type.

This test fails if any module (free, enterprise, or custom) reintroduces the pattern —
including a third-party app-store module under custom/.
"""

import ast
from pathlib import Path

from fullfinity.engine.testing import TestCase


def _adds_uiview_type(class_node: ast.ClassDef) -> bool:
    """True if this class inherits UiView AND has a `_selection_add` with a "type" key."""
    inherits_uiview = False
    selection_add_type = False
    for stmt in class_node.body:
        if not isinstance(stmt, ast.Assign):
            continue
        targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
        if "__inherit__" in targets and isinstance(stmt.value, ast.Constant) and stmt.value.value == "UiView":
            inherits_uiview = True
        if "_selection_add" in targets and isinstance(stmt.value, ast.Dict):
            for key in stmt.value.keys:
                if isinstance(key, ast.Constant) and key.value == "type":
                    selection_add_type = True
    return inherits_uiview and selection_add_type


class TestViewTypeOwnership(TestCase):
    async def test_no_module_adds_a_view_type(self):
        root = Path(__file__).resolve().parents[3]  # -> fullfinity/
        offenders = []
        for area in ("modules", "enterprise", "custom"):
            area_dir = root / area
            if not area_dir.exists():
                continue
            for py in area_dir.rglob("*.py"):
                if "/models/" not in str(py):
                    continue
                try:
                    tree = ast.parse(py.read_text())
                except (SyntaxError, UnicodeDecodeError):
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.ClassDef) and _adds_uiview_type(node):
                        offenders.append(f"{py.relative_to(root)}::{node.name}")

        self.assertEqual(
            sorted(offenders),
            [],
            "These add a view type via `_selection_add` on UiView.type — view types must "
            "live only in core's base UiView.type Selection (modules/core/models/ui_view.py); "
            f"a bespoke screen should be a Client action instead: {sorted(offenders)}",
        )
