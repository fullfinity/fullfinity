# SPDX-License-Identifier: Apache-2.0
"""An embedded list on a Form sits under something that names it.

A scalar field draws its caption; an embedded list never does, and relies on its container —
a tab, or a titled column/paper/fieldset/accordion. In an untitled column it is a bare table
with "Add an Item" under it and nothing saying what the rows are. Nothing raises, and it
shipped sixteen times, so `check --only views` reports it.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_embedded_lists_are_named

FIELDS = {"lines": {"type": "OneToMany"}, "tags": {"type": "ManyToMany"}, "name": {"type": "Char"}}


def _col(content, **extra):
    return {"type": "column", "span": 6, "content": content, **extra}


LINES = {"type": "field", "name": "lines"}


class EmbeddedListNamedGateTest(TestCase):
    def test_a_list_in_an_untitled_column_is_reported(self):
        arch = [{"type": "row", "content": [_col([LINES])]}]
        self.assertEqual(len(check_embedded_lists_are_named(arch, "Form", FIELDS)), 1)

    def test_a_list_loose_at_the_root_is_reported(self):
        self.assertEqual(len(check_embedded_lists_are_named([LINES], "Form", FIELDS)), 1)

    def test_a_tab_or_a_titled_column_names_it(self):
        in_tab = [{"type": "tabs", "content": [{"type": "tab", "title": "Lines", "content": [LINES]}]}]
        titled = [{"type": "row", "content": [_col([LINES], title="Pay Tiers")]}]
        self.assertEqual(check_embedded_lists_are_named(in_tab, "Form", FIELDS), [])
        self.assertEqual(check_embedded_lists_are_named(titled, "Form", FIELDS), [])

    def test_only_a_list_is_judged(self):
        # A ManyToMany defaults to tags, which carry their own caption; so does a scalar.
        arch = [{"type": "row", "content": [_col([{"type": "field", "name": "tags"}, {"type": "field", "name": "name"}])]}]
        self.assertEqual(check_embedded_lists_are_named(arch, "Form", FIELDS), [])
        explicit = [{"type": "row", "content": [_col([{"type": "field", "name": "tags", "properties": {"widget": "List"}}])]}]
        self.assertEqual(len(check_embedded_lists_are_named(explicit, "Form", FIELDS)), 1)

    def test_a_hidden_field_and_a_wizard_are_not_judged(self):
        hidden = [{"type": "field", "name": "lines", "properties": {"visible": False}}]
        self.assertEqual(check_embedded_lists_are_named(hidden, "Form", FIELDS), [])
        self.assertEqual(check_embedded_lists_are_named([LINES], "Wizard", FIELDS), [])
