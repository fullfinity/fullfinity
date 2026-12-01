# SPDX-License-Identifier: Apache-2.0
"""A UI effect never hands the form a value the save would refuse.

`_controlled_edits` freezes fields once a record reaches a state where editing them would
be wrong. An effect fired by a field that IS still editable can re-derive a frozen one
anyway — the reported case was editing a line on a confirmed sales order, whose `lines`
effect re-derived the frozen Commitment Date. The new value landed in the form, went out
with the save, and came back as "this record cannot be modified", with nothing the user
could do about it.

So the effect layer drops what the freeze locks and restores what the record holds. The
effect stays correct where the record is editable and silent where it isn't — no effect
has to know which states froze which of its outputs.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k ui_effect_frozen
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestUiEffectRespectsControlledEdits(TestCase):
    async def _contact_with_effect(self, vals, rules):
        """A Contact carrying one effect that writes both a frozen and an excluded field.

        Declared here rather than borrowed from a shipped model so the test pins the ENGINE
        behaviour and can't be invalidated by an app changing its own freeze rules.
        """
        Contact = get_model("Contact")
        contact = await Contact.new(vals, False)
        contact._ui_effect_fields = [{"dependency": "name", "function": "_derive_from_name"}]
        contact._calculate_field_deps = []

        async def _derive_from_name():
            contact._data["website"] = "https://derived.example"
            contact._data["job_position"] = "Derived"

        setattr(contact, "_derive_from_name", _derive_from_name)

        # Patch the MODEL, which is what the freeze resolver reads its rules from. A record
        # is a cursor whose class is named after the model but is not the model, so patching
        # `type(contact)` set the rules somewhere nothing consults.
        original_rules = Contact._controlled_edits
        Contact._controlled_edits = rules
        self.addCleanup(lambda: setattr(Contact, "_controlled_edits", original_rules))
        return contact

    # `tax_number` stands in for the state a real rule keys on ("Confirmed", "Posted").
    RULES = [
        {
            "id": "test_freeze",
            "condition": "Q(tax_number__eq='frozen')",
            "exclusions": ["job_position"],
        }
    ]

    async def test_a_frozen_field_is_neither_reported_nor_changed(self):
        contact = await self._contact_with_effect(
            {"id": 4242, "name": "Frozen Co", "tax_number": "frozen", "website": "https://kept.example"},
            self.RULES,
        )

        _instance, changed = await contact.trigger_ui_effects("name")

        self.assertNotIn("website", changed, "a frozen field must not come back as changed")
        self.assertEqual(
            contact._data["website"],
            "https://kept.example",
            "the record's own value must survive the effect",
        )

    async def test_a_field_the_rule_excludes_still_changes(self):
        """The freeze is per FIELD — what the rule leaves editable keeps working."""
        contact = await self._contact_with_effect(
            {"id": 4242, "name": "Frozen Co", "tax_number": "frozen", "website": "https://kept.example"},
            self.RULES,
        )

        _instance, changed = await contact.trigger_ui_effects("name")

        self.assertIn("job_position", changed)
        self.assertEqual(contact._data["job_position"], "Derived")

    async def test_an_unfrozen_record_gets_the_derived_value(self):
        """Same effect, same rule, a state the rule doesn't match: nothing is held back."""
        contact = await self._contact_with_effect(
            {"id": 4242, "name": "Open Co", "tax_number": "", "website": "https://kept.example"},
            self.RULES,
        )

        _instance, changed = await contact.trigger_ui_effects("name")

        self.assertIn("website", changed)
        self.assertEqual(contact._data["website"], "https://derived.example")

    async def test_a_record_being_created_is_never_frozen(self):
        """Freeze conditions are written about SAVED records. Evaluating one against a
        half-built create form would lock fields the save would have accepted — the form
        could not be filled in at all. (The client applies the same rule.)"""
        contact = await self._contact_with_effect(
            {"name": "New Co", "tax_number": "frozen", "website": "https://kept.example"},
            self.RULES,
        )

        _instance, changed = await contact.trigger_ui_effects("name")

        self.assertIn("website", changed)
        self.assertEqual(contact._data["website"], "https://derived.example")
