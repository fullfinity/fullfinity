# SPDX-License-Identifier: Apache-2.0
"""Chrome says only what differs from its default (engine/view_defaults.py).

* A statusbar is a dot badge. It used to have to declare `widget: Badge`, and the ribbon
  collected statusbars BY that widget — so one that omitted it, or the Builder's invented
  `widget: StatusBar`, showed the record with no state at all. Now a statusbar carries no
  widget, and the props gate refuses one.
* An actionButton's `variant` changed nothing on screen except that `variant: primary` was
  a second way of writing `primary: true`. It is gone; `primary` is the one spelling, in the
  app's header and on the portal alike.
* A button (actionButton, button, inlineButton) with no `label:` reads as its method. The label is stamped at composition
  — so the served arch is translated like any authored label — and the i18n extractor
  derives the same string, so it reaches the catalogue.
"""

import os
import tempfile

from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.translation import extract_strings_from_yaml
from fullfinity.engine.view_defaults import STATUSBAR_VARIANT, apply_node_defaults, button_label
from fullfinity.engine.view_prop_schema import validate_properties
from fullfinity.engine.view_terseness import iter_redundant


class ButtonLabelTest(TestCase):
    async def test_a_method_reads_as_words(self):
        self.assertEqual(button_label("action_create_invoice"), "Create Invoice")
        self.assertEqual(button_label("action_reset_to_draft"), "Reset to Draft")
        self.assertEqual(button_label("action_save_as_template"), "Save as Template")
        self.assertEqual(button_label("confirm"), "Confirm")
        self.assertIsNone(button_label(None))
        self.assertIsNone(button_label("action_"))

    async def test_composition_labels_a_button_that_names_none(self):
        arch = [
            {"type": "actionButton", "anchor": "a", "properties": {"method": "action_post"}},
            {"type": "actionButton", "anchor": "b", "properties": {"method": "action_post", "label": "Book It"}},
            {"type": "row", "content": [{"type": "column", "content": [
                {"type": "actionButton", "anchor": "c", "properties": {"method": "action_mark_paid"}},
            ]}]},
        ]
        apply_node_defaults(arch)
        self.assertEqual(arch[0]["properties"]["label"], "Post")
        self.assertEqual(arch[1]["properties"]["label"], "Book It")  # an authored label wins
        self.assertEqual(arch[2]["content"][0]["content"][0]["properties"]["label"], "Mark Paid")

    async def test_every_button_type_is_labelled_the_same_way(self):
        # A kanban card's ⋮ menu item written like an actionButton (method + icon, no label)
        # rendered as a bare icon: only actionButton was labelled. Every button is now.
        arch = [
            {"type": "inlineButton", "anchor": "m", "properties": {"method": "action_merge", "icon": "Merge"}},
            {"type": "button", "properties": {"method": "action_adjust_quantity"}},
            # An EMPTY label is an authored icon-only button — kept, never derived.
            {"type": "button", "properties": {"method": "action_adjust_quantity", "label": ""}},
            # A link button's label is its field's, not a method's.
            {"type": "linkButton", "properties": {"name": "invoice_count", "method": "action_view_invoices"}},
        ]
        apply_node_defaults(arch)
        self.assertEqual(arch[0]["properties"]["label"], "Merge")
        self.assertEqual(arch[1]["properties"]["label"], "Adjust Quantity")
        self.assertEqual(arch[2]["properties"]["label"], "")
        self.assertNotIn("label", arch[3]["properties"])

    async def test_the_extractor_collects_the_derived_label(self):
        # A label that exists only at composition must still reach the catalogue, or every
        # unlabelled button stays English in every language.
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "views.yaml")
            with open(path, "w") as fh:
                fh.write(
                    "- data_type: UiView\n"
                    "  identifier: probe\n"
                    "  arch:\n"
                    "  - type: actionButton\n"
                    "    anchor: action_approve_request\n"
                    "    properties:\n"
                    "      method: action_approve_request\n"
                )
            strings = [s for s, _where in extract_strings_from_yaml(path, [])]
        self.assertIn("Approve Request", strings)


class RetiredSpellingsTest(TestCase):
    async def test_a_statusbar_names_no_widget(self):
        with self.assertRaises(UserError):
            validate_properties({"widget": "Badge"}, element_type="statusbar", file_path="v")
        validate_properties({"variant": "light", "colors": {"Done": "green"}}, element_type="statusbar", file_path="v")

    async def test_an_action_button_has_no_variant(self):
        with self.assertRaises(UserError):
            validate_properties({"method": "go", "variant": "primary"}, element_type="actionButton", file_path="v")
        validate_properties({"method": "go", "primary": True}, element_type="actionButton", file_path="v")


class RestatedChromeTest(TestCase):
    def _found(self, arch, view_type="Form"):
        return [(name, key) for name, _p, key, _r in iter_redundant(arch, view_type, {})]

    async def test_a_dot_variant_on_a_statusbar_is_reported(self):
        arch = [{"type": "statusbar", "name": "state", "properties": {"variant": STATUSBAR_VARIANT}}]
        self.assertEqual(self._found(arch), [("state", "variant")])
        arch[0]["properties"]["variant"] = "light"  # a real choice stays
        self.assertEqual(self._found(arch), [])

    async def test_a_label_the_method_already_gives_is_reported(self):
        arch = [
            {"type": "actionButton", "anchor": "x", "properties": {"method": "action_confirm", "label": "Confirm"}},
            {"type": "actionButton", "anchor": "y", "properties": {"method": "action_mark_done", "label": "Mark as Done"}},
        ]
        self.assertEqual(self._found(arch), [("x", "label")])
        # Header buttons on lists are labelled by the same composition, so they are judged too.
        self.assertEqual(self._found(arch, "List"), [("x", "label")])
