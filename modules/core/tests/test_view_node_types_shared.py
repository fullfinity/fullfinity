# SPDX-License-Identifier: Apache-2.0
"""The node types each view type draws (rule T1): one table, generated for the browser.

The server refuses any other node type in a view whose vocabulary is declared (each renderer
ignores what it doesn't draw, so the element would save and never appear). The Builder's
palette offers only these — from the generated copy, so the two cannot disagree.

The table is only as good as its claim that each renderer DRAWS what it lists, so that claim is
pinned too: every type listed for a view must be dispatched on by that view's renderer. A type
listed but never drawn is the same silent drop, approved by the gate meant to catch it — search
views listed `field` for a year while 40 search-view `field` nodes rendered nothing, and five
calendars authored an event `PopOver` the Calendar never read.
"""

import glob
import json
import os
import re

from fullfinity.engine.testing import TestCase
from fullfinity.engine import view_prop_schema
from fullfinity.engine.view_inheritance_validation import NODE_TYPES as VIEW_NODE_TYPES, validate_view_structure

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

_APP = "app/src/components/"
# The toolbar above every data view draws its root `actionButton`s.
_TOOLBAR = _APP + "Shell/ShellContent.jsx"
# Where each view type is drawn. A view type whose renderer moves updates this table — the
# test fails until it does, naming the types it can no longer find.
_RENDERERS = {
    "Form": [_APP + "Form/**"],
    "Wizard": [_APP + "Wizard/**", _APP + "Form/**"],
    # A List's mobile `card:` is drawn by the Kanban card grammar.
    "List": [_APP + "List/**", _APP + "Kanban/KanbanContent.jsx", _APP + "Kanban/FieldRenderer.jsx", _TOOLBAR],
    "Kanban": [_APP + "Kanban/**", _TOOLBAR],
    "Search": ["app/src/utils/searchArchState.js"],
    "Dashboard": [_APP + "Dashboard/**"],
    "Calendar": [_APP + "Calendar/**", _TOOLBAR],
    "Gantt": [_APP + "Gantt/**", _TOOLBAR],
    "Map": [_APP + "Map/**", _TOOLBAR],
    "FieldDeck": [_APP + "FieldDeck/**"],
    "DocumentBrowser": [_APP + "DocumentBrowser/**"],
    "OrgChart": [_APP + "OrgChart/**"],
    "PortalDetail": ["fullfinity/modules/portal/utils/view_renderer.py"],
    "PortalList": ["fullfinity/modules/portal/utils/view_renderer.py"],
}

# A view's root container is found by `viewArchRoot()` — the one top-level node that is not
# chrome — so its `type` is a label, drawn by being the root rather than by a branch on it.
_ROOT_CONTAINER_TYPES = {"FieldDeck": "fielddeck"}


def _renderer_source(view_type):
    source = []
    for pattern in _RENDERERS[view_type]:
        for path in sorted(glob.glob(os.path.join(_REPO, pattern), recursive=True)):
            if os.path.isfile(path) and ".test." not in path and path.endswith((".js", ".jsx", ".py")):
                with open(path) as fh:
                    source.append(fh.read())
    return "\n".join(source)


def _dispatches_on(source, node_type):
    """Does the renderer branch on this type? `case 'x'`, `type === 'x'`, `['x', …].includes(`,
    `new Set(['x', …])`, Python `== "x"`. The form renderer lowercases before its switch, so the
    lowercased spelling counts too — but only those two spellings: matching case-insensitively
    would take a `widget === 'Title'` as evidence that `title` nodes are drawn."""
    for spelling in {node_type, node_type.lower()}:
        lit = r"""['"]%s['"]""" % re.escape(spelling)
        patterns = [
            r"\bcase\s+" + lit, r"[!=]==?\s*" + lit, lit + r"\s*[!=]==?",
            r"\[[^\]\n]*" + lit + r"[^\]\n]*\]\s*\.includes\(", r"new Set\(\[[^\]]*" + lit,
        ]
        if any(re.search(p, source) for p in patterns):
            return True
    # The date/place views pick their fields by role (`display_mode: start`), and the
    # document browser by the view's collected field list — both are field nodes being read.
    return node_type == "field" and bool(re.search(r"\bdisplay_mode\b|\?\.fields\b", source))


class ViewNodeTypesTests(TestCase):
    async def test_every_listed_type_is_a_real_node_type(self):
        for view, types in VIEW_NODE_TYPES.items():
            self.assertEqual(sorted(types - view_prop_schema.NODE_TYPES), [], view)

    async def test_every_listed_type_is_drawn_by_its_renderer(self):
        if not os.path.isdir(os.path.join(_REPO, "app", "src")):
            self.skipTest("frontend source not shipped in this tree")
        self.assertEqual(sorted(VIEW_NODE_TYPES), sorted(_RENDERERS), "a view type has no renderer listed here")
        undrawn = {}
        for view, types in VIEW_NODE_TYPES.items():
            source = _renderer_source(view)
            self.assertTrue(source, f"{view}: no renderer source found at {_RENDERERS[view]}")
            missing = sorted(
                t for t in types
                if not _dispatches_on(source, t)
                and not (_ROOT_CONTAINER_TYPES.get(view) == t and "viewArchRoot(" in source)
            )
            if missing:
                undrawn[view] = missing
        self.assertEqual(
            undrawn, {},
            "These node types are allowed by view_inheritance_validation.NODE_TYPES but their "
            "view's renderer never dispatches on them, so they would save and draw nothing. "
            "Draw them, or take them out of the vocabulary.",
        )

    async def test_a_form_element_in_a_list_is_refused(self):
        findings = validate_view_structure([{"content": [{"type": "paper", "content": []}]}], view_type="List")
        self.assertTrue(any("(T1)" in f for f in findings))

    async def test_a_list_still_takes_its_own_grammar(self):
        findings = validate_view_structure(
            [{"content": [{"type": "field", "name": "x"}, {"type": "sum", "name": "y"}]}], view_type="List"
        )
        self.assertFalse(any("(T1)" in f for f in findings))

    async def test_the_browser_reads_this_list(self):
        path = os.path.join(_REPO, "app", "src", "utils", "sharedVocabulary.generated.js")
        if not os.path.exists(path):
            self.skipTest("frontend source not shipped in this tree")
        with open(path) as fh:
            source = fh.read()
        match = re.search(r"export const VIEW_NODE_TYPES = (\{.*?\n\});", source, re.S)
        self.assertIsNotNone(match, "sharedVocabulary.generated.js carries no VIEW_NODE_TYPES — rebuild")
        self.assertEqual(
            json.loads(match.group(1)),
            {view: sorted(types) for view, types in VIEW_NODE_TYPES.items()},
            "The Builder's palette differs from view_inheritance_validation.NODE_TYPES — rebuild.",
        )
