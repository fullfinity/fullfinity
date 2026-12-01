# SPDX-License-Identifier: Apache-2.0
"""A record's change log is kept exactly as written.

The `Tracking` messages are the audit trail of a record — who changed which field, from
what, to what, and when. Bookkeeping law (in Germany, the GoBD) requires that log to be as
unalterable as the bookings it describes, so no one may edit or delete an entry. Notes and
messages people write stay editable; reader-side state on an entry does too.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestChangeLogImmutable(TestCase):
    async def _entry(self):
        Contact = get_model("Contact")
        contact = (await Contact.create(name="Audit Trail Doc", city="Bonn"))[0]
        await contact.update(city="Köln")
        entries = await get_model("Message").filter(
            model="Contact", document=contact.id, message_type="Tracking"
        ).all()
        self.assertTrue(entries)
        return contact, entries[0]

    async def test_an_entry_cannot_be_rewritten(self):
        _contact, entry = await self._entry()
        for vals in ({"content": "nothing happened"}, {"tracking_changes": {"event": "created"}},
                     {"document": entry.document + 1}, {"message_type": "Note"}):
            with self.assertRaises(UserError):
                await entry.update(**vals)
        fresh = await get_model("Message").filter(id=entry.id).first()
        self.assertEqual((fresh.content, fresh.message_type), (entry.content, "Tracking"))

    async def test_an_entry_cannot_be_deleted_even_by_an_administrator(self):
        _contact, entry = await self._entry()
        async with self.act_as_role("core_admin"):
            with self.assertRaises(UserError):
                await get_model("Message").filter(id=entry.id).delete()
        self.assertIsNotNone(await get_model("Message").filter(id=entry.id).first())

    async def test_an_entry_goes_with_its_record(self):
        """Deleting a record that may be deleted (nothing keeps it) clears its history."""
        contact, entry = await self._entry()
        await contact.delete()
        self.assertIsNone(await get_model("Message").filter(id=entry.id).first())

    async def test_a_note_stays_editable(self):
        contact, _entry = await self._entry()
        note = (await get_model("Message").create(
            model="Contact", document=contact.id, message_type="Note", content="first draft",
        ))[0]
        await note.update(content="second draft")
        await note.delete()
        self.assertIsNone(await get_model("Message").filter(id=note.id).first())
