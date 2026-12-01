# SPDX-License-Identifier: Apache-2.0
"""The ui-effect endpoint must run against the record the form is showing.

A form addresses its record by the id in the URL, and a route parameter is a STRING. The
endpoint types the id before it will use it, and `"28"` is not an `int` — so the id was
dropped and the effect ran against a record with no id at all. Nothing raised: the effect
simply answered for a blank record, and every calculated field that resolves by querying
for its own rows recomputed as if the record were brand new. Those answers are posted
back into the form, so a SAVED record's derived values were overwritten with a new
record's on the first inline edit (a receipt's `has_tracked_lines` flipping False took
the lot/expiry columns of its lines grid off the screen).

This pins the identity, not the symptom: whatever the effect is, it must see the record's
own id.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k UiEffectRecordIdentity
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Request:
    """Just enough of a Request for the handler: it only reads the JSON body."""

    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class TestUiEffectRecordIdentity(TestCase):
    async def _ids_seen_for(self, posted_id):
        """Run one effect through the endpoint and report the id it ran against."""
        from fullfinity.engine.api.api import perform_ui_effect

        Contact = get_model("Contact")
        contact = await Contact.create(name="ui effect identity", entity_type="Company")
        seen = []

        async def _record_the_id(self):
            seen.append(self.id)

        original = Contact.onchange_entity_type
        Contact.onchange_entity_type = _record_the_id
        try:
            request = _Request({
                "id": posted_id(contact.id),
                "field_name": "entity_type",
                "init_mode": False,
                "vals": {"name": "ui effect identity", "entity_type": "Company"},
                "fields": ["name", "entity_type"],
            })
            await perform_ui_effect(request, "Contact")
        finally:
            Contact.onchange_entity_type = original
        return contact.id, seen

    async def test_a_string_id_still_names_the_record(self):
        record_id, seen = await self._ids_seen_for(str)
        self.assertEqual(seen, [record_id])

    async def test_an_integer_id_is_unchanged(self):
        record_id, seen = await self._ids_seen_for(int)
        self.assertEqual(seen, [record_id])

    async def test_a_virtual_key_is_not_a_record(self):
        """A row the client invented has no server id — it must stay id-less, not raise."""
        _, seen = await self._ids_seen_for(lambda _: "VirtualID_abc")
        self.assertEqual(seen, [None])
