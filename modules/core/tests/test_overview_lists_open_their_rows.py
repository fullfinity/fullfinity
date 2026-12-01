# SPDX-License-Identifier: Apache-2.0
"""Guard: a list on an Overview page opens the record behind each row.

A ``CompactList`` row is clickable only when the node names a ``method``; without one
the widget draws the same table with no hover, no pointer and no handler. Nothing raises
— the page renders, the rows are there — which is how every overview in the product
(nineteen of them, thirty-eight lists) shipped with dead rows: a user reading "Late
Orders" could see MO-00001 and not reach it.

The rule: on a view whose model is an ``*Overview``, every ``CompactList`` declares a
``method``, and that method is defined on the model. A wizard's preview list (a
customer statement) is a different surface and is not covered.

Scans statically (no DB) so it covers every module whether or not it is installed.
"""

import ast
import glob
import os

import yaml

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
SOURCE_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")


def _methods_by_model():
    """Map model class name -> the set of method names its source defines."""
    methods = {}
    for root in SOURCE_ROOTS:
        for path in glob.glob(os.path.join(REPO_ROOT, root, "**", "models", "*.py"), recursive=True):
            try:
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
            except Exception:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                names = {
                    stmt.name
                    for stmt in node.body
                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
                methods.setdefault(node.name, set()).update(names)
    return methods


def _walk(nodes):
    for node in nodes or []:
        if isinstance(node, dict):
            yield node
            yield from _walk(node.get("content"))


def _dead_lists(arch, model_methods):
    """CompactList nodes in ``arch`` with no row method, or one the model lacks."""
    offenders = []
    for node in _walk(arch):
        if node.get("type") != "field":
            continue
        properties = node.get("properties") or {}
        if properties.get("widget") != "CompactList":
            continue
        method = properties.get("method")
        if not method:
            offenders.append((node.get("name"), "no method"))
        elif method not in model_methods:
            offenders.append((node.get("name"), f"method {method} is not defined on the model"))
    return offenders


class OverviewListsOpenTheirRowsTest(TestCase):
    async def test_every_overview_list_opens_its_rows(self):
        methods = _methods_by_model()
        offenders = []
        for root in SOURCE_ROOTS:
            for path in glob.glob(os.path.join(REPO_ROOT, root, "**", "*.yaml"), recursive=True):
                try:
                    with open(path, encoding="utf-8") as fh:
                        records = yaml.safe_load(fh)
                except Exception:
                    continue
                if not isinstance(records, list):
                    continue
                for record in records:
                    if not isinstance(record, dict) or record.get("data_type") != "UiView":
                        continue
                    model, arch = record.get("model"), record.get("arch")
                    if not model or not str(model).endswith("Overview") or not isinstance(arch, list):
                        continue
                    for name, why in _dead_lists(arch, methods.get(model, set())):
                        offenders.append(
                            f"{os.path.relpath(path, REPO_ROOT)}: {record.get('identifier')} "
                            f"({model}.{name}: {why})"
                        )
        self.assertEqual(
            offenders,
            [],
            "These overview lists render rows nobody can open. Give the CompactList a "
            "`method:` (an `async def action_open_<x>(self, item_id=None, **kwargs)` on the "
            "overview model returning get_action(..., record_id=item_id)) and make sure "
            "every row dict carries the record's `id`:\n  " + "\n  ".join(offenders),
        )

    async def test_detector_flags_a_dead_list(self):
        """Positive control: the sweep above is only worth its runtime if it still bites."""
        arch = [{"type": "row", "content": [{"type": "column", "span": 6, "content": [
            {"type": "field", "name": "late_list", "properties": {"widget": "CompactList"}},
        ]}]}]
        self.assertEqual(_dead_lists(arch, {"action_open_order"}), [("late_list", "no method")])

        arch[0]["content"][0]["content"][0]["properties"]["method"] = "action_open_ordr"
        self.assertEqual(len(_dead_lists(arch, {"action_open_order"})), 1)

        arch[0]["content"][0]["content"][0]["properties"]["method"] = "action_open_order"
        self.assertEqual(_dead_lists(arch, {"action_open_order"}), [])
