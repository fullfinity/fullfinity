# SPDX-License-Identifier: Apache-2.0
"""Pure reference-migration transforms that carry a Builder customization across a base change.

These back the `-u all` replay that keeps a customer's DB-stored customizations working when a
release renames/removes a base field, model, or view anchor (see builder_reference_migration).
Pure in-memory arch transforms — no DB — so they assert directly.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import env_ctx, get_model
from fullfinity.engine.builder_reference_migration import (
    rewrite_field,
    prune_field,
    rewrite_anchor,
    rehome_anchor,
    rewrite_q_field,
    rewrite_report_ops_field,
    prune_report_ops_field,
    rewrite_report_ops_anchor,
    rehome_report_ops_anchor,
    rewrite_report_content_field,
    rewrite_report_content_anchor,
    ChangeSet,
    _flag_q_refs,
)
from fullfinity.engine.builder_reference_replay import (
    carry_field_rename, carry_field_delete, carry_anchor_rename, carry_anchor_remove,
    _carry_reports,
)


def _sample():
    """A realistic customer Builder view: adds x_priority inside a base tab, drags base `total`
    into a new section, and a visible-condition on their note references `total`."""
    return {"operations": [
        {"action": "add", "position": "inside", "target": {"anchor": "sales_details"},
         "value": {"type": "field", "name": "x_priority", "properties": {"widget": "SelectCombo"}}},
        {"action": "add", "position": "after", "target": {"field": "total"},
         "value": {"type": "field", "name": "x_note", "properties": {"visible": "Q(total__gt=0)"}}},
        {"action": "modify", "target": "field:total", "value": {"properties": {"label": "Grand Total"}}},
    ]}


class FieldRenameTest(TestCase):
    async def test_rewrites_targets_and_is_idempotent(self):
        arch = _sample()
        cs = rewrite_field(arch, "total", "amount")
        ops = arch["operations"]
        self.assertEqual(ops[1]["target"]["field"], "amount")   # dict target
        self.assertEqual(ops[2]["target"], "field:amount")      # string shorthand target
        self.assertEqual(ops[0]["target"], {"anchor": "sales_details"})  # anchor op untouched
        self.assertTrue(any(c.kind == "rewrite-field" for c in cs.changes))
        # The STRUCTURAL rewrite is idempotent — replaying the entry makes no further node/target
        # edits. (A `Q(...)` ref is only flagged, not rewritten yet, so it may re-flag; the
        # id-clock replays each ledger entry once per DB, so that isn't a recurring notice.)
        second = rewrite_field(arch, "total", "amount")
        self.assertEqual([c for c in second.changes if c.kind == "rewrite-field"], [])

    async def test_q_condition_referencing_field_is_rewritten(self):
        arch = _sample()
        cs = rewrite_field(arch, "total", "amount")
        # The `visible: Q(total__gt=0)` is now safely rewritten via the AST (not just flagged).
        visible = arch["operations"][1]["value"]["properties"]["visible"]
        self.assertEqual(visible, "Q(amount__gt=0)")
        self.assertTrue(any(c.kind == "rewrite-field" and "condition" in c.detail for c in cs.changes))


class AnchorRenameTest(TestCase):
    async def test_rewrites_anchor_targets(self):
        arch = _sample()
        rewrite_anchor(arch, "sales_details", "sales_general")
        self.assertEqual(arch["operations"][0]["target"], {"anchor": "sales_general"})


class AnchorRemoveTest(TestCase):
    async def test_rehome_moves_customer_content_not_deletes_it(self):
        arch = _sample()
        cs = rehome_anchor(arch, "sales_details", "sales_summary")
        op0 = arch["operations"][0]
        self.assertEqual(op0["target"], {"anchor": "sales_summary"})
        self.assertEqual(op0["value"]["name"], "x_priority")  # their content survives, just moves
        self.assertTrue(any(c.kind == "rehome-anchor" for c in cs.changes))

    async def test_remove_without_rehome_prunes_the_operation(self):
        arch = _sample()
        cs = rehome_anchor(arch, "sales_details", None)
        self.assertEqual(len(arch["operations"]), 2)
        self.assertTrue(any(c.kind == "prune-anchor" for c in cs.changes))


class FieldRemoveTest(TestCase):
    async def test_orphaned_ops_pruned_artifact_stays_valid(self):
        arch = _sample()
        cs = prune_field(arch, "total")
        # Both ops that TARGET `total` (dict + shorthand) are orphaned and dropped; the
        # anchor op (their own x_priority) is untouched.
        self.assertEqual(len(arch["operations"]), 1)
        self.assertEqual(arch["operations"][0]["target"], {"anchor": "sales_details"})
        self.assertTrue(any(c.kind == "prune-field" for c in cs.changes))

    async def test_embedded_field_node_removed_from_layout(self):
        # A custom-model view body (full content arch, not operations) showing base `total`.
        arch = {"type": "form", "content": [
            {"type": "field", "name": "x_priority"},
            {"type": "field", "name": "total"},
        ]}
        prune_field(arch, "total")
        names = [n["name"] for n in arch["content"]]
        self.assertEqual(names, ["x_priority"])


class CarryReplayTest(TestCase):
    """DB round-trip: the `-u all` carry rewrites/prunes real module=None (Builder) UiView
    records. Uses existing Contact fields so the post-carry re-validation passes (a real upgrade
    has the new field in the registry before replay runs)."""

    async def _builder_view(self, identifier, fields):
        UiView = get_model("UiView")
        return await UiView.create(
            name=identifier, identifier=identifier, type="Form", model="Contact",
            arch=[{"content": [
                {"type": "field", "name": f, "properties": {"widget": "TextInput"}} for f in fields
            ]}],
        )

    async def test_carry_field_rename_rewrites_builder_view(self):
        env = env_ctx.get()
        view = await self._builder_view("carry_rename_view", ["email"])
        carried = await carry_field_rename(env, "Contact", "email", "name")  # both are real fields
        self.assertTrue(carried)
        reloaded = await get_model("UiView").filter(id=view.id).first()
        names = [n["name"] for n in reloaded.arch[0]["content"]]
        self.assertEqual(names, ["name"])  # email reference carried to name

    async def test_carry_field_delete_prunes_builder_view(self):
        env = env_ctx.get()
        view = await self._builder_view("carry_delete_view", ["name", "email"])
        carried = await carry_field_delete(env, "Contact", "email")
        self.assertTrue(carried)
        reloaded = await get_model("UiView").filter(id=view.id).first()
        names = [n["name"] for n in reloaded.arch[0]["content"]]
        self.assertEqual(names, ["name"])  # email node pruned, artifact still valid

    async def test_carry_no_op_when_no_reference(self):
        env = env_ctx.get()
        await self._builder_view("carry_noop_view", ["name"])
        carried = await carry_field_rename(env, "Contact", "email", "phone")
        self.assertEqual(carried, [])  # nothing referenced `email` — no change, no notice


class AnchorCarryReplayTest(TestCase):
    """DB round-trip for anchor ledger actions: a base-view anchor rename rewrites Builder view
    targets; an anchor removal re-homes the customer's content to a surviving anchor. The base
    carries both anchors so the rewritten target re-validates (a real upgrade renamed the anchor
    in the base first)."""

    async def _base_and_child(self, child_target_anchor, child_value):
        UiView = get_model("UiView")
        base = await UiView.create(
            name="Anchor Base", identifier="anchor_carry_base", type="Form", model="Contact",
            arch=[{"content": [
                {"type": "field", "name": "name", "properties": {"widget": "TextInput"}},
                {"type": "tab", "title": "Details", "anchor": "details",
                 "properties": {"icon": "Info"}, "content": []},
                {"type": "tab", "title": "Summary", "anchor": "summary",
                 "properties": {"icon": "FileText"}, "content": []},
            ]}],
        )
        child = await UiView.create(
            name="Anchor Child", identifier="anchor_carry_child", type="Form", model="Contact",
            inherited_view=base,
            arch={"operations": [{"action": "add", "target": {"anchor": child_target_anchor},
                                  "position": "inside", "value": child_value}]},
        )
        return base, child

    async def test_carry_anchor_rename_rewrites_target(self):
        env = env_ctx.get()
        _, child = await self._base_and_child(
            "details", {"type": "field", "name": "email", "properties": {"widget": "TextInput"}})
        carried = await carry_anchor_rename(env, "Contact", "details", "summary")
        self.assertTrue(carried)
        reloaded = await get_model("UiView").filter(id=child.id).first()
        self.assertEqual(reloaded.arch["operations"][0]["target"], {"anchor": "summary"})

    async def test_carry_anchor_remove_rehomes_customer_content(self):
        env = env_ctx.get()
        _, child = await self._base_and_child(
            "details", {"type": "field", "name": "phone", "properties": {"widget": "TextInput"}})
        carried = await carry_anchor_remove(env, "Contact", "details", "summary")
        self.assertTrue(carried)
        reloaded = await get_model("UiView").filter(id=child.id).first()
        op = reloaded.arch["operations"][0]
        self.assertEqual(op["target"], {"anchor": "summary"})     # re-homed to the surviving anchor
        self.assertEqual(op["value"]["name"], "phone")            # their content survived the move


class ReportOverlayCarryDBTest(TestCase):
    """DB round-trip: a base field rename carries a Builder report OVERLAY — both the source-of-truth
    builder_ops AND the compiled content. Overlay is a module='builder' ReportTemplate inheriting a
    base report on the model. Uses real Contact fields so re-validation passes."""

    async def _overlay_on_contact(self, ops, content_body):
        env = env_ctx.get()
        contact_reg = await get_model("ModelRegistry").filter(name="Contact").first()
        RT = get_model("ReportTemplate")
        base = await RT.create(
            identifier="rc_base", name="RC Base", module="core", template_type="Report",
            content='<div data-anchor="body"></div>',
        )
        base = base[0] if hasattr(base, "__getitem__") else base
        await get_model("ReportAction").create(
            name="RC Action", identifier="rc_action", template=base.id, model=contact_reg.id,
            report_type="PDF", module="core",
        )
        overlay = await RT.create(
            identifier="rc_overlay", name="RC Overlay", module="builder", template_type="Report",
            inherited_template=base.id, builder_ops=ops,
            content=f'{{% inherit "rc_base" %}}\n{{% add inside="[data-anchor=body]" %}}{content_body}{{% endadd %}}',
        )
        return (overlay[0] if hasattr(overlay, "__getitem__") else overlay).id

    async def test_field_rename_carries_ops_and_content(self):
        env = env_ctx.get()
        ops = [{"kind": "add_field", "anchor": "body", "path": "email", "id": "x1"}]
        oid = await self._overlay_on_contact(ops, '<div data-anchor="x1">{{ email }}</div>')

        carried = await carry_field_rename(env, "Contact", "email", "name")
        self.assertTrue(carried)

        overlay = await get_model("ReportTemplate").filter(id=oid).first()
        self.assertEqual(overlay.builder_ops[0]["path"], "name")   # source-of-truth op carried
        self.assertIn("{{ name }}", overlay.content)               # compiled content carried
        self.assertNotIn("{{ email }}", overlay.content)
    """AST-based rewrite of a field ref inside a Q-expression string — safe where regex isn't."""

    async def test_rewrites_field_token_only(self):
        self.assertEqual(rewrite_q_field("Q(total__gt=0)", "total", "amount"), ("Q(amount__gt=0)", True, True))
        self.assertEqual(rewrite_q_field("Q(total=5)", "total", "amount")[0], "Q(amount=5)")

    async def test_value_is_never_touched(self):
        # Only the keyword (field) is rewritten; the string VALUE 'total' stays.
        out, changed, ok = rewrite_q_field("Q(total='total')", "total", "amount")
        self.assertEqual(out, "Q(amount='total')")
        self.assertTrue(changed and ok)

    async def test_related_segment_and_substring_left_alone(self):
        # `order__total` = total on a related model (not this one); `subtotal` = a different field.
        self.assertEqual(rewrite_q_field("Q(order__total=5)", "total", "amount"), ("Q(order__total=5)", False, True))
        self.assertEqual(rewrite_q_field("Q(subtotal__gt=0)", "total", "amount"), ("Q(subtotal__gt=0)", False, True))

    async def test_unparseable_is_reported_not_edited(self):
        out, changed, ok = rewrite_q_field("Q(total__gt=", "total", "amount")  # truncated / invalid
        self.assertEqual((out, changed, ok), ("Q(total__gt=", False, False))


class ReportOpsTest(TestCase):
    """Pure transforms over a report overlay's `builder_ops` (the source of truth that compiles to
    the report's Jinja). Field refs are dotted paths in op['path'] / columns[].path; the targeted
    anchor is op['anchor']."""

    def _ops(self):
        return [
            {"kind": "add_field", "anchor": "so_totals", "path": "total", "id": "x1"},
            {"kind": "add_field", "anchor": "so_totals", "path": "order.total", "id": "x2"},  # related — leave
            {"kind": "add_table", "anchor": "lines",
             "columns": [{"path": "total", "th_id": "c1"}, {"path": "name", "th_id": "c2"}]},
            {"kind": "format", "anchor": "header", "styles": {"bold": True}},
        ]

    async def test_field_rename_paths_and_columns_related_left_alone(self):
        ops = self._ops()
        rewrite_report_ops_field(ops, "total", "amount")
        self.assertEqual(ops[0]["path"], "amount")
        self.assertEqual(ops[1]["path"], "order.total")  # leading segment 'order' — untouched
        self.assertEqual([c["path"] for c in ops[2]["columns"]], ["amount", "name"])

    async def test_field_delete_prunes_block_and_column(self):
        ops = self._ops()
        prune_report_ops_field(ops, "total")
        self.assertFalse(any(op.get("path") == "total" for op in ops))       # field block gone
        table = [op for op in ops if op["kind"] == "add_table"][0]
        self.assertEqual([c["path"] for c in table["columns"]], ["name"])    # column gone

    async def test_anchor_rename_retargets_ops(self):
        ops = self._ops()
        rewrite_report_ops_anchor(ops, "so_totals", "totals")
        self.assertEqual([op["anchor"] for op in ops[:2]], ["totals", "totals"])

    async def test_anchor_remove_rehomes_then_prunes(self):
        ops = self._ops()
        rehome_report_ops_anchor(ops, "so_totals", "summary")
        self.assertEqual(ops[0]["anchor"], "summary")
        self.assertEqual(ops[0]["path"], "total")           # content preserved, just moved
        ops2 = self._ops()
        rehome_report_ops_anchor(ops2, "so_totals", None)
        self.assertEqual(len(ops2), 2)                       # the two so_totals ops dropped

    async def test_content_field_rewrite_only_inside_expressions(self):
        # `{{ total }}` rewritten; a related path and the static-text label 'Total' are not.
        out, n = rewrite_report_content_field('<span>Total:</span> {{ total }} {{ order.total }}', "total", "amount")
        self.assertEqual(out, '<span>Total:</span> {{ amount }} {{ order.total }}')
        self.assertEqual(n, 1)

    async def test_content_anchor_rewrite_both_forms(self):
        out, n = rewrite_report_content_anchor(
            '<div data-anchor="totals"></div> {% add name="[data-anchor=totals]" %}', "totals", "summary")
        self.assertIn('data-anchor="summary"', out)
        self.assertIn("[data-anchor=summary]", out)
        self.assertEqual(n, 2)


class QDetectionTest(TestCase):
    async def test_token_boundaries(self):
        cases = [
            ("Q(total__gt=0)", True),          # lookup form (the common one)
            ("Q(total=5)", True),              # operator form
            ('Q(state="x") & Q(total__lt=9)', True),
            ("Q(subtotal__gt=0)", False),      # `total` is a substring of another field
            ("Q(total_line=1)", False),        # a different field entirely
            ("Q(amount__gt=0)", False),        # unrelated
        ]
        for expr, want in cases:
            cs = ChangeSet()
            _flag_q_refs({"properties": {"visible": expr}}, "total", cs)
            got = any(c.kind == "flag-q" for c in cs.changes)
            self.assertEqual(got, want, f"{expr!r} flagged={got} want={want}")
