# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Report Builder — per-company overlay resolution, op serialization, R5/R6 gate, persistence.

The in-place Report Builder lets a user customize an existing report by dragging on the rendered
page; the customization is a company-scoped extension that leaves the shipped base untouched and
only applies when printing for that company. These tests lock that behavior plus the
ops→directives compiler (including the drag gestures: move, move_column, add_block, add_field,
and a field dragged into the line table).
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import env_ctx, get_model
from fullfinity.engine.template_compiler import extract_anchor_map
from fullfinity.engine.builder.reports import _overlay_content, _serialize_ops
from fullfinity.enterprise.builder.routes.builder_reports import list_reports


BASE_CONTENT = (
    '<div data-anchor="root">'
    '<h1 data-anchor="title">{{ t(\'Sales Order\') }}</h1>'
    '<p data-anchor="who">Hello {{ name }}</p>'
    '<span data-anchor="tag">Draft</span>'
    '</div>'
)


class SerializeOpsTest(TestCase):
    def test_each_gesture_compiles(self):
        amap = extract_anchor_map(BASE_CONTENT)
        assert set(amap) >= {"root", "title", "who", "tag"}
        assert amap["tag"]["static"] is True  # no Jinja inside → editable label

        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "title", "kind": "label", "text": "Order Confirmation"},
            {"anchor": "who", "kind": "hide"},
            {"anchor": "tag", "kind": "format", "styles": {"bold": True, "align": "center", "color": "#ff0000"}},
        ])
        assert '{% replace name="[data-anchor=title]" %}' in out
        assert "Order Confirmation</h1>" in out
        assert '{% remove name="[data-anchor=who]" %}' in out
        assert '{% attributes "[data-anchor=tag]" %}' in out
        assert 'class += "fw-bold"' in out and 'class += "text-center"' in out
        assert 'style += "color: #ff0000;"' in out

    def test_style_vocabulary_maps_to_report_css_classes(self):
        # The shared Style panel emits italic/muted/size/space alongside bold/align/color, each
        # resolving to a real report.css utility class (no invented CSS).
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "tag", "kind": "format", "styles": {
                "italic": True, "muted": True, "size": "sm", "space": "m", "align": "right"}},
        ])
        assert 'class += "fst-italic"' in out
        assert 'class += "text-muted"' in out
        assert 'class += "fs-7"' in out      # size sm
        assert 'class += "mb-3"' in out      # space m
        assert 'class += "text-end"' in out  # align right
        # An empty/unknown key contributes no stray class line.
        assert 'class += ""' not in out

    def test_hide_is_dim_in_editor_remove_on_save(self):
        # In the editor a hidden element stays visible-but-dimmed (so it's selectable / un-hideable);
        # the saved overlay actually removes it from the printed report.
        editor = _serialize_ops(BASE_CONTENT, [{"anchor": "who", "kind": "hide"}], editor=True)
        saved = _serialize_ops(BASE_CONTENT, [{"anchor": "who", "kind": "hide"}])
        assert 'opacity:0.35' in editor and "remove" not in editor
        assert '{% remove name="[data-anchor=who]" %}' in saved and "opacity" not in saved

    def test_field_stacked_layout(self):
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email", "label": "Email",
             "position": "after", "id": "f1", "layout": "stacked"},
        ])
        # a stacked field = a plain description list (label above value); the layout styles it
        assert '<dl class="field"' in out and '<dt>{{ t("Email") | e }}</dt>' in out and '<dd>{{ email }}</dd>' in out

    def test_beside_a_structural_element_falls_back(self):
        # Dropping a field beside a divider must NOT wrap it (which breaks the divider) — it falls
        # back to a plain before/after. Beside a heading DOES wrap into a 2-column row.
        table = '<div data-anchor="root"><h6 data-anchor="cust">Customer</h6><hr data-anchor="rule"></div>'
        onhr = _serialize_ops(table, [{"anchor": "rule", "kind": "add_field", "path": "x", "label": "X", "position": "right", "id": "a"}])
        assert "replace name=" not in onhr and "d-flex" not in onhr
        onh6 = _serialize_ops(table, [{"anchor": "cust", "kind": "add_field", "path": "x", "label": "Addr", "position": "right", "id": "b"}])
        # a 2-column flex row like the base Invoice/Delivery Address layout (each column flex:1)
        assert "d-flex gap-5" in onh6 and "flex:1" in onh6 and 'data-anchor="cust"' in onh6

    def test_beside_an_added_field_wraps_into_two_columns(self):
        # Dropping a field to the RIGHT of a field YOU added (a custom field — no base `source`) must
        # make a 2-column row, not stack below it. The wrapper reuses the added field's own HTML as
        # the untouched cell, so it works exactly like beside-ing a base field. (Relies on ops
        # applying in document order — the add of f1 runs before the replace that wraps it.)
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email", "label": "Email", "position": "after", "id": "f1"},
            {"anchor": "f1", "kind": "add_field", "path": "phone", "label": "Phone", "position": "right", "id": "f2"},
        ])
        assert '{% replace name="[data-anchor=f1]" %}' in out       # wraps the added field…
        assert "d-flex gap-5" in out and 'data-anchor="f1"' in out and 'data-anchor="f2"' in out  # …into a 2-col row
        assert '{% add after="[data-anchor=f1]" %}' not in out      # NOT stacked below

    def test_chained_beside_grows_one_flat_even_row(self):
        # Drop B beside A, then C beside B: the row must grow FLAT — one d-flex, every field an
        # equal `flex:1` column — not nest (which would pin A at 50% and halve each later field).
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "a", "label": "A", "position": "after", "id": "f1"},
            {"anchor": "f1", "kind": "add_field", "path": "b", "label": "B", "position": "right", "id": "f2"},
            {"anchor": "f2", "kind": "add_field", "path": "c", "label": "C", "position": "right", "id": "f3"},
        ])
        # First beside wraps f1+f2 into ONE flex row with anchored cells…
        assert '{% replace name="[data-anchor=f1]" %}' in out
        assert 'data-anchor="rbcell_f1"' in out and 'data-anchor="rbcell_f2"' in out
        # …and C appends a sibling cell next to f2's cell — not another nested wrapper.
        assert '{% add after="[data-anchor=rbcell_f2]" %}' in out
        assert 'data-anchor="rbcell_f3"' in out
        assert out.count("d-flex gap-5") == 1  # exactly one row → 3 equal columns, no nesting

    def test_column_ops_pair_th_and_td(self):
        table = (
            '<table><thead><tr>'
            '<th data-anchor="c_qty">Qty</th><th data-anchor="c_price">Price</th>'
            '</tr></thead><tbody>{% for line in lines %}<tr>'
            '<td data-anchor="cell_qty">{{ line.qty }}</td><td data-anchor="cell_price">{{ line.price }}</td>'
            '</tr>{% endfor %}</tbody></table>'
        )
        out = _serialize_ops(table, [
            {"anchor": "c_qty", "kind": "remove_column", "td_anchor": "cell_qty"},
            {"anchor": "c_price", "kind": "add_column", "td_anchor": "cell_price",
             "position": "after", "label": "Tax", "cell": "line.tax"},
        ])
        # Remove hits BOTH the header th and the row-template td.
        assert '{% remove name="[data-anchor=c_qty]" %}' in out
        assert '{% remove name="[data-anchor=cell_qty]" %}' in out
        # Add inserts a <th> and a matching <td> with the line field.
        assert '{% add after="[data-anchor=c_price]" %}<th>{{ t("Tax") | e }}</th>' in out
        assert '{% add after="[data-anchor=cell_price]" %}<td>{{ line.tax }}</td>' in out

    def test_hide_column_removes_header_and_row_cells(self):
        # Hiding a column header must take the whole column — the paired td_anchor hides the row
        # cells too, so the header doesn't vanish leaving a stray data column behind.
        table = (
            '<table><thead><tr><th data-anchor="c_qty">Qty</th></tr></thead>'
            '<tbody>{% for line in lines %}<tr><td data-anchor="cell_qty">{{ line.qty }}</td></tr>'
            '{% endfor %}</tbody></table>'
        )
        out = _serialize_ops(table, [{"anchor": "c_qty", "kind": "hide", "td_anchor": "cell_qty"}])
        assert '{% remove name="[data-anchor=c_qty]" %}' in out      # header gone
        assert '{% remove name="[data-anchor=cell_qty]" %}' in out   # AND the row cells

    def test_layout_op_inlines_a_standard_field(self):
        # Shipped templates STACK (label above value), so "Label: value" on a STANDARD field is
        # the customization: it adds the .inline class to fold the <dl> onto one line.
        table = '<div data-anchor="root"><dl data-anchor="f" class="field"><dt>X</dt><dd>{{ x }}</dd></dl></div>'
        out = _serialize_ops(table, [{"anchor": "f", "kind": "layout", "value": "inline"}])
        assert '{% attributes "[data-anchor=f]" %}' in out and 'class += "inline"' in out
        # The default (stacked) records no op.
        assert _serialize_ops(table, [{"anchor": "f", "kind": "layout", "value": "stacked"}]) != ""
        assert _serialize_ops(table, [{"anchor": "f", "kind": "layout", "value": None}]) == ""

    def test_a_stacked_op_saved_before_the_default_flipped_still_compiles(self):
        # Overlays saved when templates were inline carry `layout: stacked`. Removing a class the
        # base no longer has is a no-op, but it must still COMPILE — dropping the branch would
        # break every one of those saved customizations.
        table = '<div data-anchor="root"><dl data-anchor="f" class="field"><dt>X</dt><dd>{{ x }}</dd></dl></div>'
        out = _serialize_ops(table, [{"anchor": "f", "kind": "layout", "value": "stacked"}])
        assert 'class -= "inline"' in out

    def test_an_added_field_stacks_by_default(self):
        # No `layout` key at all — the default has to match what every shipped template does now,
        # or a field added through the Builder looks unlike the ones beside it.
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email", "label": "Email",
             "position": "after", "id": "f1"},
        ])
        assert '<dl class="field"' in out and 'field inline' not in out

    def test_add_field_and_unknown_anchor_skipped(self):
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email", "label": "Email", "position": "after"},
            {"anchor": "does_not_exist", "kind": "hide"},  # dropped (anchor gone)
        ])
        assert '{% add after="[data-anchor=who]" %}' in out and "{{ email }}" in out
        assert "does_not_exist" not in out

    def test_add_field_relation_renders_display_name(self):
        # A M2O field serializes to a nested dict in the report context; the compiler must emit
        # its display_name, not `{{ parent }}` (which would dump the whole record). A scalar on
        # the same model stays a raw expression.
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "parent", "label": "Parent", "position": "after"},
            {"anchor": "root", "kind": "add_field", "path": "name", "label": "Name", "position": "inside"},
        ], model_name="Contact")
        assert "{{ parent.display_name }}" in out
        assert "{{ parent }}" not in out
        assert "{{ name }}" in out  # scalar untouched

    def test_add_field_beside_wraps_in_flex_row(self):
        # "Right of" wraps the target + the new field in a flex row via a replace, keeping the
        # original element (and its anchor) inside.
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email", "label": "Email", "position": "right"},
        ])
        assert '{% replace name="[data-anchor=who]" %}' in out
        # Uses the base report's own flex utilities (d-flex gap-5) so the two columns match the
        # shipped Invoice/Delivery Address layout — no invented inline CSS.
        assert "d-flex" in out and 'style="flex:1"' in out
        assert 'data-anchor="who"' in out  # original element preserved inside the wrapper
        assert "{{ email }}" in out

    def test_move_reorders_element(self):
        # Drag-to-reorder emits a {% move %}, and the engine actually reorders when it's applied.
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "tag", "kind": "move", "dest_anchor": "title", "position": "before"},
        ])
        assert '{% move "[data-anchor=tag]" before="[data-anchor=title]" %}' in out

        from fullfinity.engine.template_compiler import parse_extension_directives, apply_operations
        result = apply_operations(BASE_CONTENT, parse_extension_directives(out)["operations"])
        assert result.index('data-anchor="tag"') < result.index('data-anchor="title"')
        assert "{{ name }}" in result  # Jinja survives the move's soup round-trip

    def test_move_column_pairs_th_and_td(self):
        table = (
            '<table><thead><tr>'
            '<th data-anchor="c_qty">Qty</th><th data-anchor="c_price">Price</th>'
            '</tr></thead><tbody>{% for line in lines %}<tr>'
            '<td data-anchor="cell_qty">{{ line.qty }}</td><td data-anchor="cell_price">{{ line.price }}</td>'
            '</tr>{% endfor %}</tbody></table>'
        )
        out = _serialize_ops(table, [
            {"anchor": "c_price", "kind": "move_column", "td_anchor": "cell_price",
             "dest_anchor": "c_qty", "dest_td_anchor": "cell_qty", "position": "before"},
        ])
        assert '{% move "[data-anchor=c_price]" before="[data-anchor=c_qty]" %}' in out
        assert '{% move "[data-anchor=cell_price]" before="[data-anchor=cell_qty]" %}' in out

    def test_field_dragged_into_line_table(self):
        # Dropping a field onto the line table adds a column whose cell binds the loop variable +
        # the field's display_name, resolved against the LINE model (not the report model).
        table = (
            '<table><thead><tr><th data-anchor="c_qty">Qty</th></tr></thead>'
            '<tbody>{% for line in lines %}<tr><td data-anchor="cell_qty">{{ line.qty }}</td></tr>'
            '{% endfor %}</tbody></table>'
        )
        out = _serialize_ops(table, [
            {"anchor": "c_qty", "kind": "add_column", "td_anchor": "cell_qty", "position": "after",
             "label": "Parent", "field_path": "parent", "line_model": "Contact",
             "th_id": "th_new", "td_id": "td_new"},
        ])
        assert '<th data-anchor="th_new">{{ t("Parent") | e }}</th>' in out
        assert '<td data-anchor="td_new">{{ line.parent.display_name }}</td>' in out

    def test_add_block_inserts_anchored_block(self):
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "title", "kind": "add_block", "block": "divider", "position": "after", "id": "blk1"},
            {"anchor": "root", "kind": "add_block", "block": "text", "text": "Notes", "position": "inside", "id": "blk2"},
        ])
        assert '{% add after="[data-anchor=title]" %}<hr data-anchor="blk1"/>' in out
        assert '<div data-anchor="blk2">{{ t("Notes") | e }}</div>' in out

    def test_added_field_carries_anchor(self):
        # An inserted field gets a data-anchor from its op id so it can be selected/moved next.
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email", "label": "Email",
             "position": "after", "id": "fld1"},
        ])
        assert 'data-anchor="fld1"' in out and "{{ email }}" in out

    def test_edit_an_element_added_this_session(self):
        # A field dropped this session (its data-anchor is the op id, not in the base) can then be
        # formatted and moved — those ops resolve against the added id, AND actually apply when the
        # overlay is rendered (apply_operations re-resolves each op against the mutated document, so
        # a directive can target an element an earlier directive just added).
        from fullfinity.engine.template_compiler import parse_extension_directives, apply_operations

        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email", "label": "Email", "position": "after", "id": "fld9"},
            {"anchor": "fld9", "kind": "format", "styles": {"bold": True}},
            {"anchor": "fld9", "kind": "move", "dest_anchor": "title", "position": "before"},
        ])
        assert '{% attributes "[data-anchor=fld9]" %}' in out
        assert '{% move "[data-anchor=fld9]" before="[data-anchor=title]" %}' in out

        result = apply_operations(BASE_CONTENT, parse_extension_directives(out)["operations"])
        assert 'data-anchor="fld9"' in result           # the added field survived
        assert "fw-bold" in result                        # format applied to the added element
        assert result.index('fld9') < result.index('data-anchor="title"')  # move applied (now above title)
        assert "{{ email }}" in result                    # its Jinja binding is intact for the render step

    def test_add_table_from_relation(self):
        # Dragging a list relation builds a repeating table looping it, with an anchored starter
        # column bound to the line's display_name.
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "root", "kind": "add_table", "relation": "lines", "line_model": "Contact",
             "position": "inside", "id": "tbl1",
             "columns": [{"label": "Lines", "path": "", "th_id": "th0", "td_id": "td0"}]},
        ])
        assert "{% for line in lines %}" in out
        assert 'data-anchor="tbl1"' in out
        assert 'data-anchor="th0"' in out and '{{ t("Lines") | e }}</th>' in out
        assert 'data-anchor="td0"' in out and "{{ line.display_name }}" in out

    def test_add_table_placeholder_before_relation_picked(self):
        # A Table block with no relation yet renders a selectable placeholder, not a broken table.
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "root", "kind": "add_table", "relation": "", "position": "inside", "id": "tbl9"},
        ])
        assert 'data-anchor="tbl9"' in out
        assert "Choose a list to repeat" in out
        assert "{% for" not in out

    def test_add_column_onto_a_just_added_table(self):
        # Chaining: create a table, then drop a field on it as a new column — the column's paired
        # th/td resolve even though the table's cells exist only in this overlay (not the base).
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "root", "kind": "add_table", "relation": "lines", "line_model": "Contact",
             "label": "Lines", "position": "inside", "id": "tbl1", "th_id": "th0", "td_id": "td0"},
            {"anchor": "th0", "kind": "add_column", "td_anchor": "td0", "position": "after",
             "label": "Email", "field_path": "email", "line_model": "Contact", "th_id": "th1", "td_id": "td1"},
        ])
        assert '{% add after="[data-anchor=th0]" %}<th data-anchor="th1">{{ t("Email") | e }}</th>' in out
        assert '{% add after="[data-anchor=td0]" %}<td data-anchor="td1">{{ line.email }}</td>' in out


async def _make_report(base_content):
    Report = get_model("ReportTemplate")
    Action = get_model("ReportAction")
    base = (await Report.create(
        identifier="rs_test_base", name="RS Base", content=base_content, template_type="Report", module="builder",
    ))[0]
    paper = await get_model("PaperFormat").filter().first()
    action = (await Action.create(
        name="RS Test", identifier="rs_test_action", template=base.id,
        model=(await get_model("ModelRegistry").filter(name="Contact").first()).id,
        paper_format=paper.id if paper else None, report_type="HTML", module="builder",
    ))[0]
    return base, action


class PerCompanyOverlayTest(TestCase):
    async def test_overlay_applies_only_for_its_company(self):
        from fullfinity.engine.reports import generate_pdf_bytes

        base, action = await _make_report(BASE_CONTENT)
        contact = await get_model("Contact").create(name="Studio Contact")
        env = env_ctx.get()

        # The report render needs a user in context; its default company is the print company.
        # env is shared across tests, so restore user/company context in `finally`.
        orig_user, orig_companies = env.user_id, env.active_company_ids
        admin = (await get_model("User").create(
            name="RS User", email="rsuser@example.com", hashed_password="x"
        ))[0]
        try:
            env.user_id = admin.id
            my_company = admin.default_company_id
            env.active_company_ids = [my_company]
            company_b = next(
                (c for c in await get_model("Company").filter().all() if c.id != my_company), None
            ) or (await get_model("Company").create(name="Studio Co B"))[0]

            Report = get_model("ReportTemplate")
            overlay_content = _overlay_content(base.identifier, _serialize_ops(
                BASE_CONTENT, [{"anchor": "title", "kind": "label", "text": "CUSTOMIZED"}]
            ))

            # An overlay for ANOTHER company must NOT apply to my print.
            other = (await Report.create(
                identifier="rs_overlay_other", name="RS Other", content=overlay_content,
                template_type="Report", inherited_template=base.id, company=company_b.id, module="builder",
            ))[0]
            html, _f, _m = await generate_pdf_bytes(action.id, model="Contact", instance_ids=[contact.id], force_html=True)
            assert b"CUSTOMIZED" not in html and b"Sales Order" in html

            # My company's overlay DOES apply.
            await other.delete()
            await Report.create(
                identifier="rs_overlay_mine", name="RS Mine", content=overlay_content,
                template_type="Report", inherited_template=base.id, company=my_company, module="builder",
            )
            html2, _f2, _m2 = await generate_pdf_bytes(action.id, model="Contact", instance_ids=[contact.id], force_html=True)
            assert b"CUSTOMIZED" in html2
            # The shipped base is untouched.
            fresh_base = await Report.filter(id=base.id).first()
            assert "Sales Order" in fresh_base.content and "CUSTOMIZED" not in fresh_base.content
        finally:
            env.user_id, env.active_company_ids = orig_user, orig_companies


class PendingOverlayPreviewTest(TestCase):
    async def test_extra_overlay_live_preview(self):
        """Mirror the edit-render path: an UNSAVED overlay injected via extra_overlay must apply
        in the force_html preview (this is what drives the live editor)."""
        from fullfinity.engine.reports import generate_pdf_bytes

        base, action = await _make_report(BASE_CONTENT)
        contact = await get_model("Contact").create(name="Preview Contact")
        env = env_ctx.get()
        orig_user, orig_companies = env.user_id, env.active_company_ids
        admin = (await get_model("User").create(
            name="RS Preview User", email="rspreview@example.com", hashed_password="x"
        ))[0]
        try:
            env.user_id = admin.id
            env.active_company_ids = [admin.default_company_id]
            overlay = _overlay_content(base.identifier, _serialize_ops(
                BASE_CONTENT, [{"anchor": "title", "kind": "label", "text": "PENDING EDIT"}]
            ))
            html, _f, _m = await generate_pdf_bytes(
                action.id, model="Contact", instance_ids=[contact.id], extra_overlay=overlay, force_html=True
            )
            assert b"PENDING EDIT" in html
            # The preview inlines the report CSS so it looks like the PDF.
            assert b"<style>" in html
        finally:
            env.user_id, env.active_company_ids = orig_user, orig_companies


class OverlayValidationTest(TestCase):
    async def test_bad_anchor_rejected(self):
        from fullfinity.engine.exceptions import UserError

        base, _action = await _make_report(BASE_CONTENT)
        Report = get_model("ReportTemplate")
        bad = _overlay_content(base.identifier, '{% remove name="[data-anchor=nope]" %}')
        raised = False
        try:
            await Report.create(
                identifier="rs_overlay_bad", name="Bad", content=bad,
                template_type="Report", inherited_template=base.id, company=env_ctx.get().company_id, module="builder",
            )
        except UserError:
            raised = True
        assert raised, "an overlay targeting a non-existent anchor must be rejected (R6)"

    async def test_builder_ops_persist(self):
        base, _action = await _make_report(BASE_CONTENT)
        ops = [{"anchor": "title", "kind": "label", "text": "Hi"}]
        overlay = (await get_model("ReportTemplate").create(
            identifier="rs_overlay_persist", name="Persist",
            content=_overlay_content(base.identifier, _serialize_ops(BASE_CONTENT, ops)),
            builder_ops=ops, template_type="Report", inherited_template=base.id,
            company=env_ctx.get().company_id, module="builder",
        ))[0]
        fresh = await get_model("ReportTemplate").filter(id=overlay.id).first()
        assert fresh.builder_ops == ops  # structured ops round-trip for the editor to reload
        assert "Hi</h1>" in fresh.content  # compiled directives preserved (not clobbered)


class LabelTranslatabilityTest(TestCase):
    def test_static_labels_and_text_are_wrapped_in_t(self):
        """Builder-authored static text — a field label, a text block, a column header — pipes
        through t() | e so it translates like a native template label (and stays XSS-safe: the
        report Jinja env doesn't autoescape). Field VALUES stay untranslated (they're data)."""
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email", "label": "Contact Email",
             "position": "after", "id": "f1"},
            {"anchor": "root", "kind": "add_block", "block": "text", "text": "Terms & Conditions",
             "style": "heading", "position": "inside", "id": "b1"},
        ])
        assert '<dt>{{ t("Contact Email") | e }}</dt>' in out   # field label → translatable
        assert '{{ t("Terms &amp; Conditions") | e }}' in out or '{{ t("Terms & Conditions") | e }}' in out
        assert "{{ email }}" in out                             # the VALUE stays as data, not t()

    def test_label_with_quotes_is_escaped_not_injectable(self):
        # A label containing a double-quote must be escaped into the Jinja string literal, never
        # break out of t("…") — otherwise it's a template-injection hole.
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "email",
             "label": 'He said "hi"', "position": "after", "id": "f1"},
        ])
        assert r'{{ t("He said \"hi\"") | e }}' in out


class FieldTypeFormattingTest(TestCase):
    async def test_builder_fields_format_by_type(self):
        """A builder-added field renders like a native template field — Date/Datetime pipe through
        the report's date filters and Monetary through | money — instead of dumping the raw value
        (2026-07-11, 5196.0). A relation still shows display_name; an explicit Format op wins."""
        from fullfinity.engine.builder.reports import _field_display_expr

        assert _field_display_expr("Activity", "deadline") == "deadline | date"        # Date
        assert _field_display_expr("Activity", "done_date") == "done_date | datetime"  # Datetime
        assert _field_display_expr("Activity", "activity_type") == "activity_type.display_name"  # M2O
        assert _field_display_expr("Activity", "name") == "name"                        # Char stays raw
        # An explicit Format choice on the field overrides the type default.
        assert _field_display_expr("Activity", "deadline", "datetime") == "deadline | datetime"

    def test_add_field_of_a_date_carries_the_date_filter(self):
        """End-to-end through the op compiler: a Date field's cell pipes | date."""
        out = _serialize_ops(BASE_CONTENT, [
            {"anchor": "who", "kind": "add_field", "path": "deadline", "label": "Due",
             "position": "after", "id": "d1"},
        ], model_name="Activity")
        assert "{{ deadline | date }}" in out


class FloatPrecisionTest(TestCase):
    def test_number_filter_honors_rounding_step(self):
        from fullfinity.engine.template_compiler import format_number
        assert format_number(8.0, rounding=0.01) == "8.00"   # 2-digit uom
        assert format_number(8.3333, rounding=1) == "8"       # whole-unit uom rounds + 0 digits
        assert format_number(1234.5, rounding=0.1) == "1,234.5"
        assert format_number(8.0, 3) == "8.000"               # fixed decimals
        assert format_number(8.0) == "8" and format_number(8.5) == "8.5"  # trimmed fallback
        assert format_number(None) == ""

    def test_float_expr_precision_and_suffix(self):
        from fullfinity.engine.base import Float
        from fullfinity.engine.builder.reports import _float_expr
        # static int precision → fixed digits
        assert _float_expr(Float(precision=3), "weight", "") == "weight | number(3)"
        # dynamic per-record uom rounding on a table row, guarded for a null relation
        assert _float_expr(Float(precision="uom__rounding"), "line.quantity", "line.") == (
            "line.quantity | number(rounding=(line.uom and line.uom.rounding))"
        )
        # unit suffix appended, guarded so a null uom just omits it
        f = Float(precision="uom__rounding", suffix_field="uom")
        assert _float_expr(f, "line.quantity", "line.") == (
            "line.quantity | number(rounding=(line.uom and line.uom.rounding))"
            " ~ ((' ' ~ (line.uom.display_name)) if line.uom else '')"
        )


class PreviewFooterPositionTest(TestCase):
    def test_running_footer_neutralized_in_preview(self):
        """The layouts' page-margin footer uses `position: running()` (WeasyPrint-only). In the
        preview that's neutralized to `position: static` (the INJECT script then moves it to the
        page bottom — WITHOUT making body a flex container, which would collapse the report's own
        justify-content rows), and only its meaningless page counter is hidden. Not hidden, not
        left at the top. The PDF path never runs through here."""
        from fullfinity.engine.reports import _inject_preview_styles

        html = _inject_preview_styles(
            "<html><head></head><body><div class='page-footer'>x</div></body></html>",
            "#123456", "System Default",
        )
        assert ".page-footer" in html and "position:static" in html    # running() neutralized
        assert ".page-number" in html and "display:none" in html       # only the counter hidden
        assert "display:flex" not in html                              # never a flex body (breaks layout)


class FragmentRenderTest(TestCase):
    async def test_fragment_renders_only_the_field_with_its_value(self):
        """The fast-add path: generate_pdf_bytes(fragment_html=…) renders just the one element with
        the record's value, no page chrome — so the editor drops it straight into the live preview."""
        from fullfinity.engine.reports import generate_pdf_bytes
        from fullfinity.engine.builder.reports import _field_html

        base, action = await _make_report(BASE_CONTENT)
        contact = (await get_model("Contact").create(name="Fragment Co."))[0]
        env = env_ctx.get()
        orig_user, orig_companies = env.user_id, env.active_company_ids
        admin = (await get_model("User").create(
            name="Frag User", email="frag@example.com", hashed_password="x"))[0]
        try:
            env.user_id = admin.id
            env.active_company_ids = [admin.default_company_id]
            frag = _field_html({"kind": "add_field", "path": "name", "label": "Name", "id": "x1"}, "Contact")
            content, _f, _m = await generate_pdf_bytes(
                action.id, model="Contact", instance_ids=[contact.id], force_html=True, fragment_html=frag)
            html = content.decode("utf-8")
            assert 'data-anchor="x1"' in html and "Fragment Co." in html   # the element + its value
            assert "<html" not in html.lower()                             # a fragment, not a full doc
        finally:
            env.user_id, env.active_company_ids = orig_user, orig_companies

    async def test_field_values_returns_a_formatted_map_once(self):
        """The one-shot values map: every scalar/to-one field formatted against the record, so the
        editor drops fields client-side with no per-add server call."""
        from fullfinity.enterprise.builder.routes.builder_reports import report_field_values

        base, action = await _make_report(BASE_CONTENT)
        contact = (await get_model("Contact").create(name="Values Co."))[0]
        # Every Builder route calls `assert_builder_admin()` first, and that check reads the
        # user's GROUPS — it is deliberately not an ACL, so the ambient test `elevate()` does
        # not lift it. Acting as a group-less user therefore fails on authorization before
        # reaching the behaviour under test. `act_as_role` supplies a real core_admin.
        async with self.act_as_role("core_admin"):
            res = await report_field_values({"report_action_id": action.id, "record_id": contact.id})
        assert res["values"].get("name") == "Values Co."   # a scalar field, formatted, keyed by path


class ListReportsTransientTest(TestCase):
    async def test_transient_model_reports_excluded(self):
        """The landing list customizes reports IN PLACE against persisted records — a report
        bound to a transient model (no DB table, nothing to print rows of) has no place there."""
        Registry = get_model("ModelRegistry")
        Action = get_model("ReportAction")

        persisted = await Registry.filter(name="Contact").first()
        transient = await Registry.filter(name="Configuration").first()
        assert persisted and not persisted.is_transient
        assert transient and transient.is_transient, "Configuration must be a transient model"

        keep = (await Action.create(
            name="RS Keep", identifier="rs_list_keep", model=persisted.id,
            report_type="PDF", module="builder",
        ))[0]
        drop = (await Action.create(
            name="RS Drop", identifier="rs_list_drop", model=transient.id,
            report_type="PDF", module="builder",
        ))[0]

        # `list_reports` is a Builder route, so it refuses a non-administrator before it
        # filters anything — and that check is on groups, which `elevate()` does not lift.
        async with self.act_as_role("core_admin"):
            ids = {r["id"] for r in (await list_reports())["reports"]}
        assert keep.id in ids  # a persisted-model report is buildable
        assert drop.id not in ids  # the transient-model report is filtered out
