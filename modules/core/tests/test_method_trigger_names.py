# SPDX-License-Identifier: Apache-2.0
"""A @Model.validate or @Model.ui_effect that names no real field fails at load.

Both are matched by NAME against what a write or a form change touched, so a typo matched
nothing and the method silently never ran — a constraint that let every bad value through,
an effect that never filled the form. Checked against the composed model at startup now.
"""

from fullfinity.engine.base import Model, get_model
from fullfinity.engine.env import _method_trigger_errors
from fullfinity.engine.testing import TestCase


class TestMethodTriggerNames(TestCase):
    def _errors(self, **methods):
        Contact = get_model("Contact")
        probe = type("TriggerProbe", (), methods)
        return _method_trigger_errors("Contact", probe, Contact._fields, {"Contact": Contact})

    def test_a_validate_on_a_missing_field_is_reported(self):
        @Model.validate("emial")
        async def check(self):
            pass

        errors = self._errors(check=check)
        self.assertEqual(len(errors), 1)
        self.assertIn("'emial'", errors[0])

    def test_an_effect_on_a_missing_field_is_reported(self):
        @Model.ui_effect("parnter")
        async def on_change(self):
            pass

        self.assertEqual(len(self._errors(on_change=on_change)), 1)

    def test_real_names_pass(self):
        @Model.validate("email", "name")
        async def check(self):
            pass

        @Model.ui_effect("name")
        async def on_change(self):
            pass

        self.assertEqual(self._errors(check=check, on_change=on_change), [])
