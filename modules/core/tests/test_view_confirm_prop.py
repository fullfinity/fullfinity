# SPDX-License-Identifier: Apache-2.0
"""A button's confirmation prompt is authored in the view and canonicalized on save.

`confirm` is the one grammar for "ask before running this method" — on an actionButton,
a Button-widget column, a LinkedRecords row action, a portal action. Authors may write
the string shorthand, the long form, or `false` to strip one inherited from a base view;
what gets STORED is always the same dict, because the portal renderer, backend view
composition and the Builder all read the stored arch and none of them should have to
know about the shorthands.

It is a misclick guard, not a permission gate — nothing here grants or denies anything.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_prop_schema import (
    ALLOWED_PROPS,
    normalize_confirm,
    normalize_arch,
    validate_properties,
)


class TestConfirmNormalization(TestCase):
    async def test_string_shorthand_becomes_a_message(self):
        self.assertEqual(normalize_confirm("Post {count} invoice(s)?"), {"message": "Post {count} invoice(s)?"})

    async def test_long_form_keeps_authored_keys(self):
        # The wire keys ARE the authored keys, so `title`/`message`/`label` stay in the
        # set the translation layer already treats as translatable.
        self.assertEqual(
            normalize_confirm({"title": "Post", "message": "Sure?", "label": "Post it", "variant": "danger"}),
            {"title": "Post", "message": "Sure?", "label": "Post it", "variant": "danger"},
        )

    async def test_true_is_a_generic_prompt_and_false_is_none(self):
        self.assertEqual(normalize_confirm(True), {})  # client supplies translated defaults
        self.assertIsNone(normalize_confirm(False))
        self.assertIsNone(normalize_confirm(None))

    async def test_bad_shapes_are_refused(self):
        for bad in ("", "   ", {"message": "x", "colour": "red"}, {"title": "no message"},
                    {"message": "m", "variant": "scary"}, 3):
            with self.assertRaises(UserError):
                normalize_confirm(bad, location="some_view")

    async def test_arch_walk_covers_buttons_and_row_actions(self):
        arch = [
            {"type": "actionButton", "properties": {"method": "action_post", "confirm": "Post it?"}},
            {
                "type": "field",
                "name": "allocations",
                "properties": {
                    "widget": "LinkedRecords",
                    "rowActions": [
                        {"method": "action_apply", "confirm": "Apply this credit?"},
                        {"method": "action_view", "confirm": False},
                    ],
                },
            },
        ]
        normalize_arch(arch, location="v")
        self.assertEqual(arch[0]["properties"]["confirm"], {"message": "Post it?"})
        row_actions = arch[1]["properties"]["rowActions"]
        self.assertEqual(row_actions[0]["confirm"], {"message": "Apply this credit?"})
        # An explicit false strips the prop entirely — nothing left for a renderer to show.
        self.assertNotIn("confirm", row_actions[1])

    async def test_confirm_is_a_declared_prop(self):
        self.assertIn("confirm", ALLOWED_PROPS)
        self.assertEqual(validate_properties({"method": "m", "confirm": "Sure?"}, "actionButton"), [])


class TestConfirmStoredOnTheView(TestCase):
    """The canonical shape must land in the STORED arch — that's what the portal renderer
    and the Builder read, neither of which runs backend view composition."""

    async def _view(self, confirm):
        UiView = get_model("UiView")
        return await UiView.create(
            identifier="test_confirm_view",
            name="Confirm Test",
            model="Contact",
            type="Form",
            arch=[
                {
                    "type": "actionButton",
                    "anchor": "confirm_probe",
                    "properties": {"label": "Do it", "method": "action_manage_company_address", "confirm": confirm},
                }
            ],
        )

    async def test_shorthand_is_normalized_on_create(self):
        view = await self._view("Manage {count} address(es)?")
        stored = (await get_model("UiView").filter(id=view[0].id).first()).arch
        self.assertEqual(stored[0]["properties"]["confirm"], {"message": "Manage {count} address(es)?"})

    async def test_update_normalizes_too(self):
        view = await self._view("first")
        await view[0].update(
            arch=[
                {
                    "type": "actionButton",
                    "anchor": "confirm_probe",
                    "properties": {
                        "label": "Do it",
                        "method": "action_manage_company_address",
                        "confirm": {"message": "second", "variant": "danger"},
                    },
                }
            ]
        )
        stored = (await get_model("UiView").filter(id=view[0].id).first()).arch
        self.assertEqual(stored[0]["properties"]["confirm"], {"message": "second", "variant": "danger"})

    async def test_invalid_confirm_fails_the_save(self):
        with self.assertRaises(UserError):
            await self._view({"message": "m", "variant": "explode"})
