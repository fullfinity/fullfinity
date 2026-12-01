# SPDX-License-Identifier: Apache-2.0
"""Guard: a transient model carries a ModelAccess rule only to say who is offered its menu.

A transient model (`_transient = True`) is never persisted — it's UI scaffolding for a
wizard, an overview, a report. The backend never runs a data-access check against one, and
the client treats transient forms (and their embedded grids) as editable without a grant.
What gates a wizard's WORK is the real permission checks its action runs on the persistent
records it touches.

What a grant DOES decide is who sees a menu that opens the model: the navigation shows a
menu only to users who may read what it opens (core/routes/main.py `menu_action_models`),
and that includes a transient screen — an app's Overview, a financial report. So:

* a READ grant on a transient model a menu opens is required config (without one the
  screen is offered to nobody, which `check --only menus` M2 reports);
* any other grant on a transient model — write/create/delete, or on one no menu opens — is
  dead config, and a footgun, because it implies (falsely) that it is what makes the wizard
  usable. This test fails on those.

Uses static analysis (AST + YAML), not the live registry, so it checks every module on
disk regardless of which ones this test DB happens to install.
"""

import ast
import glob
import os

import yaml

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _transient_model_names() -> set:
    """Class names of every model that sets `_transient = True` in its class body."""
    names = set()
    for py in glob.glob(os.path.join(REPO_ROOT, "fullfinity/**/models/**/*.py"), recursive=True):
        try:
            tree = ast.parse(open(py, encoding="utf-8").read())
        except Exception:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if not isinstance(stmt, ast.Assign):
                    continue
                if (
                    any(isinstance(t, ast.Name) and t.id == "_transient" for t in stmt.targets)
                    and isinstance(stmt.value, ast.Constant)
                    and stmt.value.value is True
                ):
                    names.add(node.name)
    return names


class TestNoTransientModelAccess(TestCase):
    async def test_transient_models_have_no_model_access(self):
        transient = _transient_model_names()
        self.assertIn("SaleReturnWizard", transient, "AST scan failed to find known transient models")

        offenders = []
        from fullfinity.engine import menu_gate

        universe = menu_gate._collect(REPO_ROOT)
        menu_models = {universe["actions"].get(m["action"]) for m in universe["menus"]} - {None}

        security_files = (
            glob.glob(os.path.join(REPO_ROOT, "fullfinity/modules/*/security/*.yaml"))
            + glob.glob(os.path.join(REPO_ROOT, "fullfinity/enterprise/*/security/*.yaml"))
            + glob.glob(os.path.join(REPO_ROOT, "custom/*/security/*.yaml"))
        )
        for path in security_files:
            try:
                docs = yaml.safe_load(open(path, encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(docs, list):
                continue
            for entry in docs:
                if not isinstance(entry, dict) or entry.get("data_type") != "ModelAccess":
                    continue
                if entry.get("model") not in transient:
                    continue
                menu_read_only = entry.get("model") in menu_models and not any(
                    entry.get(perm) for perm in ("write_perm", "create_perm", "delete_perm")
                )
                if not menu_read_only:
                    offenders.append(
                        (os.path.relpath(path, REPO_ROOT), entry.get("identifier"), entry.get("model"))
                    )

        self.assertEqual(
            offenders,
            [],
            "A transient model may carry only a READ grant, and only when a menu opens it — "
            "anything else is dead config (see the module docstring). Remove these entries: "
            f"{offenders}",
        )
