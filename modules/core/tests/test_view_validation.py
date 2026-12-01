# SPDX-License-Identifier: Apache-2.0
"""A List/Kanban column of a type with no flat cell/card representation — File, OneToMany,
Binary, JSON — must declare an explicit `widget:`; without one it has no default and renders
empty, which is an authoring mistake. UiView._validate_view rejects it loudly at create/update.
Guards the check in modules/core/models/ui_view.py.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError


class UnrenderableListColumnTest(TestCase):
    async def _make_list_view(self, identifier, image_props, view_type="List"):
        # Contact.image is a File field — a good stand-in for an "unrenderable" column type.
        UiView = get_model("UiView")
        return await UiView.create(
            name="Unrenderable Column Probe",
            identifier=identifier,
            type=view_type,
            model="Contact",
            arch=[
                {
                    "editable": False,
                    "content": [
                        {"type": "field", "name": "name", "properties": {"widget": "TextInput"}},
                        {"type": "field", "name": "image", "properties": image_props},
                    ],
                }
            ],
        )

    async def test_widgetless_file_column_rejected_on_list(self):
        with self.assertRaises(UserError):
            await self._make_list_view("test_probe_file_nowidget_list", {})

    async def test_widgetless_file_column_rejected_on_kanban(self):
        with self.assertRaises(UserError):
            await self._make_list_view("test_probe_file_nowidget_kanban", {}, view_type="Kanban")

    async def test_file_column_with_explicit_widget_ok(self):
        view = await self._make_list_view("test_probe_file_widget_ok", {"widget": "Image"})
        self.assertEqual(view.identifier, "test_probe_file_widget_ok")


class RelationalScalarWidgetTest(TestCase):
    """A List column bound to a relation (ManyToOne/OneToOne/ManyToMany/OneToMany) must use a
    relation-aware widget (DataCombo / MultiCombo). The List renderer hands the raw relation
    value — an {id, display_name} object, or an array for to-many — to the widget; a scalar
    text/number widget stringifies it to "[object Object]". A List's mobile `card:` block is
    exempt (Kanban grammar collapses the object to display_name first). Guards the check in
    modules/core/models/ui_view.py.
    """

    async def _make_list_view(self, identifier, field, view_type="List", card=None):
        UiView = get_model("UiView")
        root = {
            "editable": False,
            "content": [
                {"type": "field", "name": "name", "properties": {"widget": "TextInput"}},
                field,
            ],
        }
        if card is not None:
            root["card"] = card
        return await UiView.create(
            name="Relational Scalar Widget Probe",
            identifier=identifier,
            type=view_type,
            model="Contact",
            arch=[root],
        )

    async def test_m2o_with_text_widget_rejected_on_list(self):
        with self.assertRaises(UserError):
            await self._make_list_view(
                "test_probe_m2o_text_list",
                {"type": "field", "name": "company", "properties": {"widget": "Text"}},
            )

    async def test_m2m_with_text_widget_rejected_on_list(self):
        with self.assertRaises(UserError):
            await self._make_list_view(
                "test_probe_m2m_text_list",
                {"type": "field", "name": "categories", "properties": {"widget": "Text"}},
            )

    async def test_m2o_with_datacombo_ok(self):
        view = await self._make_list_view(
            "test_probe_m2o_datacombo_ok",
            {"type": "field", "name": "company", "properties": {"widget": "DataCombo"}},
        )
        self.assertEqual(view.identifier, "test_probe_m2o_datacombo_ok")

    async def test_m2m_with_multicombo_ok(self):
        view = await self._make_list_view(
            "test_probe_m2m_multicombo_ok",
            {"type": "field", "name": "categories", "properties": {"widget": "MultiCombo"}},
        )
        self.assertEqual(view.identifier, "test_probe_m2m_multicombo_ok")

    async def test_scalar_char_column_with_text_ok(self):
        # A genuine scalar column with Text is fine — the rule targets relations only.
        view = await self._make_list_view(
            "test_probe_char_text_ok",
            {"type": "field", "name": "email", "properties": {"widget": "Text"}},
        )
        self.assertEqual(view.identifier, "test_probe_char_text_ok")

    async def test_m2o_text_inside_card_block_ok(self):
        # The mobile `card:` block is Kanban grammar (relation collapsed to display_name
        # before the widget), so a scalar widget on a relation is legitimate there.
        view = await self._make_list_view(
            "test_probe_m2o_text_card_ok",
            {"type": "field", "name": "company", "properties": {"widget": "DataCombo"}},
            card=[
                {
                    "type": "field",
                    "name": "company",
                    "properties": {"widget": "Text"},
                }
            ],
        )
        self.assertEqual(view.identifier, "test_probe_m2o_text_card_ok")


class LinkButtonFieldBindingTest(TestCase):
    """A linkButton with a `name` is a stat button whose value comes from that model
    field — an unknown name is silently dropped from the fetch and renders blank, so it
    must be rejected loudly. A navigation-only linkButton omits `name` and keys on its
    `method`. Guards the check in modules/core/models/ui_view.py.
    """

    async def _make_form(self, identifier, button):
        UiView = get_model("UiView")
        return await UiView.create(
            name="LinkButton Probe",
            identifier=identifier,
            type="Form",
            model="Contact",
            arch=[
                {
                    "content": [
                        {"type": "field", "name": "name", "properties": {"widget": "TextInput"}},
                        button,
                    ],
                }
            ],
        )

    async def test_linkbutton_unknown_field_rejected(self):
        with self.assertRaises(UserError):
            await self._make_form(
                "test_probe_linkbutton_bad_name",
                {"type": "linkButton", "name": "not_a_real_field", "properties": {"label": "Nope"}},
            )

    async def test_linkbutton_real_field_ok(self):
        view = await self._make_form(
            "test_probe_linkbutton_real_field",
            {"type": "linkButton", "name": "name", "properties": {"label": "Name"}},
        )
        self.assertEqual(view.identifier, "test_probe_linkbutton_real_field")

    async def test_navigation_linkbutton_without_name_ok(self):
        view = await self._make_form(
            "test_probe_linkbutton_nav_only",
            {"type": "linkButton", "properties": {"label": "Go", "method": "some_action"}},
        )
        self.assertEqual(view.identifier, "test_probe_linkbutton_nav_only")


class PerRowDeleteRuleTest(TestCase):
    """`delete` on an embedded list accepts a per-row Q-expression as well as a boolean.

    The rule decides which rows carry a delete affordance ("only the ones the user added"),
    so it is evaluated against the CHILD row — and therefore validated against the child
    model, not the model the form is on. A rule naming a field the child doesn't have is an
    authoring mistake that would otherwise fail silently in the browser, leaving every row
    deletable or none.
    """

    async def _make_form(self, identifier, delete_value):
        UiView = get_model("UiView")
        return await UiView.create(
            name="Per-row delete probe",
            identifier=identifier,
            type="Form",
            model="Contact",
            arch=[
                {
                    "content": [
                        {"type": "field", "name": "name", "properties": {"widget": "TextInput"}},
                        {
                            "type": "field",
                            "name": "contacts",
                            "properties": {"widget": "List", "delete": delete_value},
                        },
                    ],
                }
            ],
        )

    async def test_delete_boolean_still_accepted(self):
        view = await self._make_form("test_probe_delete_bool", False)
        self.assertEqual(view.identifier, "test_probe_delete_bool")

    async def test_delete_rule_on_child_field_ok(self):
        """`active` is a field of the CHILD model — the rule is about child rows."""
        view = await self._make_form("test_probe_delete_rule_ok", "Q(active=True)")
        self.assertEqual(view.identifier, "test_probe_delete_rule_ok")

    async def test_delete_rule_with_unknown_field_rejected(self):
        with self.assertRaises(UserError):
            await self._make_form("test_probe_delete_rule_bad", "Q(not_a_real_field=True)")
