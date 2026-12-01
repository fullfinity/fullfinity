# SPDX-License-Identifier: Apache-2.0
"""A Selection refuses a choice spelled like an identifier (engine/fields.py).

The stored string is what the dropdown shows, so `"balance_sheet"` reaches the user as
"balance_sheet". This used to be a build-time scan of model files; it is now the field's own
rule, so it also covers what the scan never read — a choice contributed through
`_selection_add`, and a Selection built outside a class body.
"""

from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.fields import Selection, identifier_shaped_choices, refuse_identifier_choices
from fullfinity.engine.testing import TestCase


class SelectionChoicesReadAsLabelsTest(TestCase):
    async def test_an_identifier_choice_is_refused(self):
        with self.assertRaises(ORMError) as caught:
            Selection(choices=["Draft", "as_of", "posted"])
        self.assertIn("as_of", str(caught.exception))
        self.assertIn("posted", str(caught.exception))

    async def test_labels_and_standard_tokens_are_accepted(self):
        Selection(choices=["Balance Sheet", "Profit & Loss", "As of Date"])
        Selection(choices=["ltr", "rtl"])        # the HTML `dir` attribute
        Selection(choices=["km", "mi"])          # unit symbols are how a unit is written
        Selection(choices=["301", "302"])        # numeric codes
        self.assertEqual(identifier_shaped_choices(["A4", "Draft", "x"]), ["x"])

    async def test_a_contributed_choice_is_held_to_the_same_rule(self):
        with self.assertRaises(ORMError) as caught:
            refuse_identifier_choices(["Archived", "on_hold"], "Model 'Task': _selection_add on 'state'")
        self.assertIn("_selection_add on 'state'", str(caught.exception))
