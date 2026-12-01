# SPDX-License-Identifier: Apache-2.0
"""A UI effect reports what it CHANGED — never the edit that triggered it.

The client sends the value it just set and applies whatever comes back. Echoing the
trigger field can therefore only overwrite the client's own state, and it does so
destructively: a relation the user cleared round-trips as a null that reads as "nothing
to save", so the clear is dropped from the payload and the old value survives the save.

An effect that genuinely rewrites its own trigger still has to be reported, or the client
would keep showing the raw value it typed.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestUiEffectTriggerEcho(TestCase):
    async def test_untouched_trigger_is_not_reported(self):
        """Contact.is_company has no effect behind it — nothing should come back."""
        Contact = get_model("Contact")
        contact = await Contact.new({"name": "Echo Co", "is_company": True}, False)
        _instance, changed = await contact.trigger_ui_effects("is_company")
        self.assertNotIn("is_company", changed)

    async def test_effect_that_rewrites_its_own_trigger_is_still_reported(self):
        """The one case the recursion cannot carry: an effect writing the field it fired on.
        The client holds the raw value it sent, so it has to hear the correction."""
        Contact = get_model("Contact")

        contact = await Contact.new({"name": "  spaced  "}, False)
        # Stand in for an effect that normalises its own trigger, without depending on one
        # existing in the shipped set today.
        contact._ui_effect_fields = [{"dependency": "name", "function": "_normalise_name"}]
        contact._calculate_field_deps = []

        async def _normalise_name():
            contact._data["name"] = contact._data["name"].strip()

        setattr(contact, "_normalise_name", _normalise_name)

        _instance, changed = await contact.trigger_ui_effects("name")
        self.assertIn("name", changed)
        self.assertEqual(contact._data["name"], "spaced")
