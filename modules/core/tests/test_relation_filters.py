# SPDX-License-Identifier: Apache-2.0
"""Guard: a relation's declared picker scope has to resolve, or the dropdown goes empty.

`ManyToOne`/`OneToOne`/`ManyToMany` may declare `filter=` — a Q-expression naming which of
the target's records are a valid answer (see fields.ManyToOne). View composition stamps it
onto every picker bound to the field, and the client hands it to `/api/name_search`, which
evaluates it against the TARGET model.

A typo in one has no loud failure mode. `Q(typ='Payable')` does not raise at import, at
view save, or at composition: it reaches the query, matches nothing, and the user sees a
dropdown with no options and no explanation. Worse, `processFilter` collapses an
unresolvable right-hand reference to `Q(id__eq=-1)` on purpose, so a filter naming a field
the SOURCE model doesn't have also fails silently, and looks identical.

So every declared filter is checked here:
  - each Q key resolves as a field path on the TARGET model,
  - each right-hand reference resolves on the SOURCE model — that side names the record
    being edited (`Q(product=product)`), not the model being searched.

Registry-scanned, because the paths routinely traverse reverse relations the engine
generates from `related_name=` and which no source scan of the target model would see
(`Q(product_lines__product=…)`). A full-suite run has every module installed; a scoped
`--module` run checks the subset it installed, and reports how many that was.
"""

from fullfinity.engine.action_builder import _inject_field_filter_into_widget, process_views
from fullfinity.engine.testing import TestCase

M2O = {"type": "ManyToOne", "related_model": "Journal", "filter": "Q(type='Bank')"}

# Value-side parsing (which right-hand names are fields vs literals/ambient bindings) lives
# in reference_surfaces.q_value_field_paths — shared with the build gate and the view
# save-time check so all three agree.


class RelationFilterTests(TestCase):
    def _declared_filters(self):
        """(source model, field, target model, filter) for every declared picker scope."""
        registry = self.env.model_registry
        for model_name in sorted(registry):
            for field_name, info in sorted((registry[model_name].get("fields") or {}).items()):
                if info.get("filter"):
                    yield model_name, field_name, info.get("related_model"), info["filter"]

    async def test_filter_keys_resolve_on_the_target_model(self):
        """Every Q key names a real field path on the model being searched.

        Delegates to `reference_surfaces.validate_relation_filter` — the same validator the
        build gate (`check --only refs`) runs, so a scope can't pass one and fail the other.
        This test additionally asserts the thing the gate cannot: that a filter is only
        declared where a target model exists to resolve it against.
        """
        import fullfinity.engine.reference_surfaces as rs

        registry = self.env.model_registry
        schema = rs.LiveSchema.from_registry(registry)
        problems = []
        checked = 0
        for model_name, field_name, target, expr in self._declared_filters():
            if not target:
                problems.append(f"{model_name}.{field_name}: filter on a field with no related model")
                continue
            checked += 1
            for _k, _r, message, _m, _f in rs.validate_relation_filter(
                expr, target, None, schema, f"{model_name}.{field_name}"
            ):
                problems.append(f"{model_name}.{field_name} -> {target}: {message}  in {expr}")
        self.assertFalse(problems, "Unresolvable relation filters:\n  " + "\n  ".join(problems))
        print(f"\n  checked {checked} declared relation filters")

    async def test_value_references_resolve_on_the_source_model(self):
        """A right-hand `=field` names the record being EDITED, so it resolves there.

        This is the half that silently degrades rather than erroring: the client turns an
        unresolvable reference into `Q(id__eq=-1)`, so the picker offers nothing at all.
        """
        import fullfinity.engine.reference_surfaces as rs

        registry = self.env.model_registry
        schema = rs.LiveSchema.from_registry(registry)
        problems = []
        for model_name, field_name, _target, expr in self._declared_filters():
            # owner-only: the left half is this test's sibling above.
            for _k, _r, message, _m, _f in rs.validate_relation_filter(
                expr, None, model_name, schema, f"{model_name}.{field_name}"
            ):
                problems.append(f"{model_name}.{field_name}: right-hand — {message}  in {expr}")
        self.assertFalse(problems, "Relation filters referencing unknown source fields:\n  " + "\n  ".join(problems))

    # A CORE model that declares a scope, so these run under `--module core` too. Binding
    # them to a model from an app (Website) made them error out with "model not found" on
    # any scoped run that didn't happen to install that app.
    STAMP_MODEL, STAMP_FIELD = "WindowAction", "search_view"

    async def test_composition_stamps_the_declared_scope(self):
        """The field's scope reaches a real composed arch, not just the helper."""
        field = self.env.model_registry[self.STAMP_MODEL]["fields"][self.STAMP_FIELD]
        self.assertTrue(field.get("filter"), "fixture: the field must declare a scope")
        node = {"type": "field", "name": self.STAMP_FIELD, "properties": {"widget": "DataCombo"}}
        await process_views(node, view_model=self.STAMP_MODEL, view_type="Form")
        self.assertEqual(node["properties"]["filter"], field["filter"])

    async def test_composition_stamps_a_field_node_with_no_properties(self):
        """An un-widgeted relation still draws a picker, so it is still scoped."""
        node = {"type": "field", "name": self.STAMP_FIELD}
        await process_views(node, view_model=self.STAMP_MODEL, view_type="Form")
        expected = self.env.model_registry[self.STAMP_MODEL]["fields"][self.STAMP_FIELD]["filter"]
        self.assertEqual(node["properties"]["filter"], expected)

    async def test_filter_is_only_declared_on_pickable_relations(self):
        """`filter=` scopes an option lookup, so it belongs to a relation that HAS one."""
        problems = [
            f"{model}.{field}"
            for model, field, target, _expr in self._declared_filters()
            if (self.env.model_registry[model]["fields"][field].get("type")) not in
            ("ManyToOne", "OneToOne", "ManyToMany")
        ]
        self.assertFalse(problems, f"filter= on a relation that draws no picker: {problems}")


class RelationFilterInjectionTests(TestCase):
    """The precedence rule: the field proposes, the view disposes."""

    async def test_view_silence_takes_the_field_scope(self):
        node = {"name": "journal", "properties": {"widget": "DataCombo"}}
        _inject_field_filter_into_widget(node, M2O)
        self.assertEqual(node["properties"]["filter"], "Q(type='Bank')")

    async def test_view_scope_replaces_rather_than_intersects(self):
        """One `contact` field offers customers on an invoice and vendors on a bill —
        AND-ing the two would leave an empty dropdown, so the view's scope is used whole."""
        node = {"name": "journal", "properties": {"widget": "DataCombo", "filter": "Q(type='Sale')"}}
        _inject_field_filter_into_widget(node, M2O)
        self.assertEqual(node["properties"]["filter"], "Q(type='Sale')")

    async def test_false_is_a_deliberate_opt_out(self):
        node = {"name": "journal", "properties": {"widget": "DataCombo", "filter": False}}
        _inject_field_filter_into_widget(node, M2O)
        self.assertIs(node["properties"]["filter"], False)

    async def test_unset_widget_is_still_a_picker(self):
        node = {"name": "journal", "properties": {}}
        _inject_field_filter_into_widget(node, M2O)
        self.assertEqual(node["properties"]["filter"], "Q(type='Bank')")

    async def test_a_list_of_child_rows_is_left_alone(self):
        """On an embedded grid `filter` asks which existing rows to SHOW. Stamping a
        picker scope there would hide saved records."""
        node = {"name": "lines", "properties": {"widget": "List"}}
        _inject_field_filter_into_widget(node, {"type": "ManyToMany", "related_model": "X", "filter": "Q(a=1)"})
        self.assertNotIn("filter", node["properties"])

    async def test_field_without_a_scope_is_a_noop(self):
        node = {"name": "journal", "properties": {"widget": "DataCombo"}}
        _inject_field_filter_into_widget(node, {"type": "ManyToOne", "related_model": "Journal", "filter": None})
        self.assertNotIn("filter", node["properties"])
