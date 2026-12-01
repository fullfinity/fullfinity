# SPDX-License-Identifier: Apache-2.0
"""A row dialog for a line model with no Form view shows the LIST's columns.

On a tablet or phone a tapped row of an embedded list opens in a dialog, editable grids
included. With no Form view for the row's model, that dialog used to be the form generated
from every stored field. `construct_form_view_from_list` builds it from the embedding list's
columns instead — the fields that list edits, a hidden column still hidden — without the
row's link back to its parent.
"""

from fullfinity.engine.action_builder import construct_form_view_from_list
from fullfinity.engine.testing import TestCase


def _field_names(arch):
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "field":
                found.append(node["name"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(arch)
    return found


class TestRowDialogFormFromList(TestCase):
    async def test_the_dialog_shows_the_lists_columns(self):
        built = await construct_form_view_from_list("SequenceValue", "dev_sequence_value_inline_list")
        self.assertIsNotNone(built)
        form_view, fields = built
        self.assertEqual(fields, ["date_key", "next_number"])
        self.assertEqual(_field_names(form_view["arch"]), ["date_key", "next_number"])
        # Two columns, never one tall one.
        columns = form_view["arch"][0]["content"]
        self.assertEqual([column["span"] for column in columns], [6, 6])

    async def test_the_link_back_is_dropped(self):
        _form, fields = await construct_form_view_from_list(
            "SequenceValue", "dev_sequence_value_inline_list", drop_field="date_key"
        )
        self.assertEqual(fields, ["next_number"])

    async def test_a_list_of_another_model_is_not_used(self):
        """The list must be the row model's: a mismatched or unknown one falls back."""
        self.assertIsNone(await construct_form_view_from_list("Contact", "dev_sequence_value_inline_list"))
        self.assertIsNone(await construct_form_view_from_list("SequenceValue", "no_such_list_view"))
