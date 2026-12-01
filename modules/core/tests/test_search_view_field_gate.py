# SPDX-License-Identifier: Apache-2.0
"""The static build-time gate over search-view fields (engine/search_view_field_gate.py).

`UiView._validate_view` is the authoritative check and runs on create AND update — but only
against a live database, so without a static gate the first thing to notice a bad view is
`-u` failing mid-transaction on someone's install. This gate lifts the same two rules to
build time.

Exercised against a synthetic module tree in a temp directory rather than the real repo:
a gate asserted only against the current source proves nothing once the source is fixed,
and mutating real files to test it is how you break someone else's running upgrade.
"""

import os
import tempfile

from fullfinity.engine.search_view_field_gate import check_search_view_fields
from fullfinity.engine.testing import TestCase

MODEL_SRC = '''
from fullfinity.engine.base import *


class Widget(Model):
    _verbose_name = "Widget"
    name = Char(max_length=64, description="Name")
    state = Selection(choices=["Draft", "Done"], description="Status")
    owner = ManyToOne("Contact", related_name="widgets", description="Owner")
    # Non-stored: a passthrough with no column of its own.
    owner_country = ManyToOne("Country", related_name="widgets", description="Country",
                              related_field="owner__country", store=False)
    # Non-stored: computed and never asked to be stored.
    label = Char(max_length=64, calculate="_calc_label", description="Label")
'''

# A field the *other* module contributes to the same model.
EXT_SRC = '''
from fullfinity.engine.base import *


class WidgetExt(Model):
    __inherit__ = "Widget"
    premium_tier = Selection(choices=["Gold", "Silver"], description="Tier")
'''


def _module(root, name, deps, model_src, views):
    d = os.path.join(root, "fullfinity", "modules", name)
    os.makedirs(os.path.join(d, "models"), exist_ok=True)
    os.makedirs(os.path.join(d, "views"), exist_ok=True)
    with open(os.path.join(d, "manifest.yaml"), "w") as fh:
        fh.write(f"name: {name}\nidentifier: {name}\ncategory: module_category_tools\n"
                 f"publisher: t\nrequires_engine: 1\nversion: '1.0'\n"
                 f"dependencies:\n" + "".join(f"- {x}\n" for x in deps))
    with open(os.path.join(d, "models", "m.py"), "w") as fh:
        fh.write(model_src)
    with open(os.path.join(d, "views", "v.yaml"), "w") as fh:
        fh.write(views)


def _view(arch_nodes):
    return ("- data_type: UiView\n  identifier: widget_search_view\n  type: Search\n"
            "  model: Widget\n  arch:\n" + arch_nodes)


class SearchViewFieldGateTest(TestCase):
    def _run(self, arch, ext=False):
        with tempfile.TemporaryDirectory() as root:
            _module(root, "base_mod", [], MODEL_SRC, _view(arch))
            if ext:
                _module(root, "ext_mod", ["base_mod"], EXT_SRC, "[]\n")
            return check_search_view_fields(root)

    async def test_a_stored_field_is_clean(self):
        self.assertEqual(self._run(
            "  - type: group\n    identifier: g\n    name: state\n"
            "  - type: filter\n    identifier: f\n    filter: (Q(state='Draft'))\n"), [])

    async def test_grouping_on_a_related_field_passthrough_is_flagged(self):
        found = self._run("  - type: group\n    identifier: g\n    name: owner_country\n")
        self.assertEqual(len(found), 1, found)
        self.assertIn("not stored", found[0])
        self.assertIn("owner_country", found[0])

    async def test_filtering_on_a_computed_field_is_flagged(self):
        found = self._run("  - type: filter\n    identifier: f\n    filter: (Q(label='x'))\n")
        self.assertEqual(len(found), 1, found)
        self.assertIn("not stored", found[0])

    async def test_browse_panel_on_a_non_stored_field_is_flagged(self):
        found = self._run("  - type: browsepanel\n    name: label\n")
        self.assertEqual(len(found), 1, found)
        self.assertIn("not stored", found[0])

    async def test_a_field_another_module_contributes_is_flagged(self):
        """The `Tax.vat_category` case: base_mod names a field ext_mod adds, so the view
        loads on a full install and is broken on any database without ext_mod."""
        found = self._run("  - type: group\n    identifier: g\n    name: premium_tier\n", ext=True)
        self.assertEqual(len(found), 1, found)
        self.assertIn("does not depend on", found[0])

    async def test_engine_level_fields_are_not_false_positives(self):
        """`active`, `id`, `created_date` are not declared in any model file. They must be
        ignored rather than reported — a gate that cries wolf gets switched off."""
        self.assertEqual(self._run(
            "  - type: filter\n    identifier: f\n    filter: (Q(active=True))\n"
            "  - type: group\n    identifier: g\n    name: created_date\n"), [])

    async def test_the_repo_itself_is_clean(self):
        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))))
        self.assertEqual(check_search_view_fields(repo), [])
