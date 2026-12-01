# SPDX-License-Identifier: Apache-2.0
"""Guard: a form never shows a count its own tab already shows.

A tab that is exactly one embedded list carries that list's row count on its label
("Members 3"). A readonly "Members: 3" field elsewhere on the same form is then a second
copy of a number already on screen — and a filtered one ("active members") is worse: two
numbers that disagree, side by side. Nothing raises when this happens, so it is pinned
here (CLAUDE.md, Golden Rule 3).

The rule (`engine/tab_lists.redundant_count_nodes`):

* a `field` node showing an `aggregate=Count("<rel>")` of a tab's list is refused. If the
  number is a real breakdown (paid vs unpaid), make it a `linkButton` stat chip; if it is
  the size of the collection, delete it — the tab shows it.
* a `linkButton` with an UNFILTERED count of a tab's list is refused: a second door to the
  same rows under the same number. Filtered chips (Opened, Clicked) are breakdowns and stay.
* a `field` in the list's own `variant: summary` footer follows the linkButton rule: a
  filtered count there (Paid / Awaiting Payment) is a breakdown, an unfiltered one repeats
  the tab. (The footer does not stop the tab being "one list" — it sums its rows.)

Scans statically — every module's models and every form as shipped, inheritance applied —
so it covers modules whether or not they are installed. A count written by hand in a
`calculate=` method declares nothing this can read: write counts as `aggregate=Count(...)`
(one query per page, CLAUDE.md "A calculated field gets the whole PAGE") and they are covered.
"""

import ast
import glob
import os

import fullfinity
from fullfinity.engine.tab_lists import redundant_count_nodes
from fullfinity.engine.testing import TestCase
# The views gate's own module universe (MODULE_ROOTS plus configured MODULE_PATHS), so the
# models scanned here are exactly the modules whose forms get composed.
from fullfinity.engine.view_gate import _module_roots, compose_forms_for_models

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _call_name(call):
    func = call.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)


def _kw(call, name):
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _scan_models():
    """(kinds, counts): {model: {field: type}}, {model: {field: (rel, filtered)}}."""
    kinds, counts = {}, {}
    for module_dir in _module_roots(REPO_ROOT):
        for path in glob.glob(os.path.join(module_dir, "**", "*.py"), recursive=True):
            if f"{os.sep}tests{os.sep}" in path:
                continue
            try:
                tree = ast.parse(open(path, encoding="utf-8").read())
            except Exception:
                continue
            for cls in ast.walk(tree):
                if not isinstance(cls, ast.ClassDef):
                    continue
                model = cls.name
                for stmt in cls.body:
                    if (
                        isinstance(stmt, ast.Assign)
                        and isinstance(stmt.targets[0], ast.Name)
                        and stmt.targets[0].id == "__inherit__"
                        and isinstance(stmt.value, ast.Constant)
                    ):
                        model = stmt.value.value
                for stmt in cls.body:
                    if not (
                        isinstance(stmt, ast.Assign)
                        and len(stmt.targets) == 1
                        and isinstance(stmt.targets[0], ast.Name)
                        and isinstance(stmt.value, ast.Call)
                    ):
                        continue
                    field, call = stmt.targets[0].id, stmt.value
                    ftype = _call_name(call)
                    if ftype:
                        kinds.setdefault(model, {})[field] = ftype
                    # A ManyToOne's related_name is a OneToMany on its target; a
                    # ManyToMany's is a ManyToMany there.
                    related = _kw(call, "related_name")
                    if (
                        ftype in ("ManyToOne", "ManyToMany")
                        and call.args
                        and isinstance(call.args[0], ast.Constant)
                        and isinstance(related, ast.Constant)
                        and isinstance(related.value, str)
                    ):
                        reverse = "OneToMany" if ftype == "ManyToOne" else "ManyToMany"
                        kinds.setdefault(call.args[0].value, {}).setdefault(related.value, reverse)
                    aggregate = _kw(call, "aggregate")
                    if (
                        isinstance(aggregate, ast.Call)
                        and _call_name(aggregate) == "Count"
                        and aggregate.args
                        and isinstance(aggregate.args[0], ast.Constant)
                    ):
                        rel = str(aggregate.args[0].value).split("__")[0]
                        counts.setdefault(model, {})[field] = (rel, _kw(aggregate, "filter") is not None)
    return kinds, counts


class NoCountBesideItsTabTest(TestCase):
    async def test_no_form_repeats_a_tab_count(self):
        kinds, counts = _scan_models()
        forms = compose_forms_for_models(REPO_ROOT, sorted(counts))
        offenders = []
        for model in sorted(counts):
            for view_id, arch in sorted((forms.get(model) or {}).items()):
                for node_type, name in redundant_count_nodes(arch, kinds.get(model, {}), counts[model]):
                    rel, filtered = counts[model][name]
                    offenders.append(
                        f"{view_id} ({model}): {node_type} '{name}' counts '{rel}'"
                        f"{' (filtered)' if filtered else ''}, which a tab already shows"
                    )
        self.assertEqual(
            offenders,
            [],
            "These forms show a count that the tab holding the same list already carries on "
            "its label. Delete it — or, for a real breakdown (paid vs unpaid), show it as a "
            "linkButton stat chip, never a readonly field:\n  " + "\n  ".join(offenders),
        )

    async def test_detector_bites(self):
        """Positive control: the sweep is only worth its runtime if it still finds one."""
        kinds = {"memberships": "OneToMany"}
        arch = [
            {"type": "propertiesPanel", "content": [
                {"type": "field", "name": "member_count"},
                {"type": "field", "name": "hidden_count", "properties": {"visible": False}},
            ]},
            {"type": "linkButton", "name": "all_count"},
            {"type": "linkButton", "name": "active_count"},
            {"type": "tabs", "content": [
                {"type": "tab", "anchor": "members", "content": [
                    {"type": "row", "content": [{"type": "column", "span": 12, "content": [
                        {"type": "field", "name": "memberships"},
                    ]}]},
                ]},
            ]},
        ]
        counts = {
            "member_count": ("memberships", True),
            "hidden_count": ("memberships", False),
            "all_count": ("memberships", False),
            "active_count": ("memberships", True),
        }
        self.assertEqual(
            redundant_count_nodes(arch, kinds, counts),
            [("field", "member_count"), ("linkButton", "all_count")],
        )
        # The list's own summary footer: a breakdown stays, the collection size does not.
        footer = {"type": "row", "content": [{"type": "column", "variant": "summary", "content": [
            {"type": "field", "name": "paid_count"},
            {"type": "field", "name": "line_count"},
        ]}]}
        tab = arch[-1]["content"][0]
        tab["content"].append(footer)
        footer_counts = {"paid_count": ("memberships", True), "line_count": ("memberships", False)}
        self.assertEqual(redundant_count_nodes(arch, kinds, footer_counts), [("field", "line_count")])
        tab["content"].pop()

        # The same list sharing its tab with a second list: no tab count, nothing redundant.
        arch[-1]["content"][0]["content"].append({"type": "field", "name": "memberships"})
        self.assertEqual(redundant_count_nodes(arch, kinds, counts), [])
