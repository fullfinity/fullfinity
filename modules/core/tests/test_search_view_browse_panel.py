# SPDX-License-Identifier: Apache-2.0
"""What a `browsepanel` node may declare.

Two rules live here. The first is the field's TYPE: a facet counts values, so it needs a
field with a bounded set of them. Boolean is one — the facet endpoint counts both values,
and the engine injects a Boolean `active` panel (Records → Active / Archived) on every
archivable model itself. It was nevertheless rejected here, so a view could not declare
that same panel in order to set its defaults, which is how Languages and Currencies open
showing the rows nobody has switched on yet.

The second is `default`, the values ticked when the view opens. Every consumer iterates it,
so a bare string would tick one facet value per character rather than one value — a shape
that renders without error and is therefore worth refusing at save.

Guards the checks in modules/core/models/ui_view.py.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase


class SearchViewBrowsePanelTest(TestCase):
    async def _make(self, identifier, arch):
        UiView = get_model("UiView")
        return await UiView.create(
            name=identifier, identifier=identifier, type="Search", model="Contact", arch=arch,
        )

    async def test_a_boolean_field_may_be_faceted(self):
        view = await self._make("probe_panel_boolean", [
            {"type": "browsepanel", "name": "active", "description": "Records"},
        ])
        self.assertIsNotNone(view)

    async def test_a_field_type_with_unbounded_values_is_rejected(self):
        # `name` is free text: one facet value per record is not a facet.
        with self.assertRaises(UserError):
            await self._make("probe_panel_char", [
                {"type": "browsepanel", "name": "name", "description": "Name"},
            ])

    async def test_default_selections_are_accepted(self):
        view = await self._make("probe_panel_default", [
            {"type": "browsepanel", "name": "active", "description": "Records",
             "default": [True, False]},
        ])
        self.assertEqual(view.arch[0]["default"], [True, False])

    async def test_a_default_on_a_RELATION_facet_is_rejected(self):
        """A relation's facet values are record ids, which differ per database — a shipped
        default would tick whichever record holds that id on the customer's install."""
        with self.assertRaises(UserError):
            await self._make("probe_panel_default_relation", [
                {"type": "browsepanel", "name": "categories", "description": "Categories",
                 "default": [3]},
            ])

    async def test_a_default_that_is_not_a_list_is_rejected(self):
        with self.assertRaises(UserError):
            await self._make("probe_panel_default_scalar", [
                {"type": "browsepanel", "name": "active", "description": "Records",
                 "default": "True"},
            ])

    async def test_the_same_rules_apply_on_UPDATE(self):
        """A module upgrade re-imports every existing view through `update()`, so a
        create-only guard would ship the broken edit on the next `-u`."""
        view = await self._make("probe_panel_update", [
            {"type": "browsepanel", "name": "active", "description": "Records"},
        ])
        with self.assertRaises(UserError):
            await view.update(arch=[
                {"type": "browsepanel", "name": "active", "description": "Records",
                 "default": "True"},
            ])


class BrowsePanelCardinalityTest(TestCase):
    """A facet must point at a BOUNDED set of values.

    The panel enumerates every distinct value in the filtered set, with counts, and the
    endpoint applies no cap — the UI simply offers "Show N more". That is right for a
    Selection, a Boolean, or a config table (stages, teams, journals, categories). It is
    wrong for anything that grows with the business: an Employee facet on an attendance
    list is one checkbox per person on the payroll, a Contact facet one per customer.
    Nothing errors — the panel just becomes unusable, and the payload unbounded, at a
    scale no test database reaches. So the rule is pinned here instead.

    Filtering by those dimensions is not lost: the search bar reaches them (several models
    widen `name_search` for exactly this reason), and the panel's "Add filter" builder can
    still target any field.
    """

    # Models whose row count grows with the customer's business, not with configuration.
    UNBOUNDED = {"Contact", "Employee", "Equipment", "Product", "ProductVariant"}

    def _facets(self):
        import ast, pathlib, yaml
        rel = {}
        for root in ("fullfinity/modules", "fullfinity/enterprise", "custom"):
            for p in pathlib.Path(root).rglob("*.py"):
                if "/models/" not in str(p):
                    continue
                try:
                    tree = ast.parse(p.read_text(errors="ignore"))
                except SyntaxError:
                    continue
                for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
                    target = cls.name
                    for st in cls.body:            # __inherit__ retargets the fields below
                        if (isinstance(st, ast.Assign) and st.targets
                                and isinstance(st.targets[0], ast.Name)
                                and st.targets[0].id == "__inherit__"
                                and isinstance(st.value, ast.Constant)):
                            target = st.value.value
                    for st in cls.body:
                        if (isinstance(st, ast.Assign) and st.targets
                                and isinstance(st.targets[0], ast.Name)
                                and isinstance(st.value, ast.Call)
                                and isinstance(st.value.func, ast.Name)
                                and st.value.func.id in ("ManyToOne", "ManyToMany", "OneToOne")
                                and st.value.args
                                and isinstance(st.value.args[0], ast.Constant)):
                            rel.setdefault(target, {})[st.targets[0].id] = st.value.args[0].value
        out = []
        for root in ("fullfinity/modules", "fullfinity/enterprise", "custom"):
            for p in pathlib.Path(root).rglob("*.yaml"):
                try:
                    docs = yaml.safe_load(p.read_text())
                except Exception:
                    continue
                if not isinstance(docs, list):
                    continue
                for rec in docs:
                    if not isinstance(rec, dict) or rec.get("type") != "Search":
                        continue
                    for n in (rec.get("arch") or []):
                        if isinstance(n, dict) and n.get("type") == "browsepanel":
                            out.append((rec.get("identifier"), rec.get("model"), n.get("name"),
                                        rel.get(rec.get("model"), {}).get(n.get("name"))))
        return out

    def test_no_facet_points_at_an_unbounded_model(self):
        offenders = [f"{ident}: {model}.{field} -> {target}"
                     for ident, model, field, target in self._facets()
                     if target in self.UNBOUNDED]
        self.assertEqual(offenders, [], "browse facets must enumerate a bounded set of values")

    def test_every_search_view_with_a_panel_still_has_one(self):
        """Removing a facet must not leave a view with an empty browse panel."""
        import collections
        by_view = collections.defaultdict(list)
        for ident, _model, field, _t in self._facets():
            by_view[ident].append(field)
        self.assertTrue(all(v for v in by_view.values()),
                        f"empty panel: {[k for k, v in by_view.items() if not v]}")
