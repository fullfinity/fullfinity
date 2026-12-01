# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A payment follow-up's remarks are notes on its thread.

Its Notes field could be typed into by no one: no role holds write access to a follow-up
status (the follow-up run and the Process/Skip/Reset actions write it). Remarks are now notes
on the record's thread, which needs only read access — and (`data` id=6,
`followup_notes_to_thread`) text an existing row still held is carried there before the column
is dropped.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting -k test_followup_notes_thread
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.accounting.migrations import followup_notes_to_thread


class TestFollowUpNotesThread(TestCase):
    async def _status(self):
        contact = await get_model("Contact").create(name="Slow Payer Ltd", is_customer=True)
        return await get_model("FollowUpStatus").create(contact=contact)

    async def _notes(self, status):
        return await get_model("Message").filter(
            model="FollowUpStatus", document=status.id, message_type="Note"
        ).all()

    async def test_a_read_only_role_can_note_a_follow_up(self):
        status = await self._status()
        for group in ("invoicing_bookkeeper", "invoicing_admin"):
            async with self.act_as_role(group) as user:
                await user.fetch_related("contact")
                await get_model("Message").create_message(
                    body=f"<p>Promised to pay Friday ({group})</p>",
                    subject="",
                    author=user.contact,
                    message_type="Note",
                    model="FollowUpStatus",
                    document=status.id,
                    contacts=[],
                    attachments=[],
                )
        self.assertEqual(len(await self._notes(status)), 2)

    async def test_existing_notes_are_carried_onto_the_thread(self):
        status = await self._status()
        empty = await self._status()
        # As a database from before the change holds it: the column, with text in one row.
        await self.execute_ddl("ALTER TABLE followupstatus ADD COLUMN notes text")
        await self.env.conn.execute(
            "UPDATE followupstatus SET notes = $1 WHERE id = $2", "Promised <b>Friday</b>\nCall back Monday", status.id
        )
        await followup_notes_to_thread(self.env)
        notes = await self._notes(status)
        self.assertEqual(
            [n.content for n in notes], ["<p>Promised &lt;b&gt;Friday&lt;/b&gt;<br>Call back Monday</p>"]
        )
        self.assertEqual(await self._notes(empty), [])
        await followup_notes_to_thread(self.env)  # idempotent
        self.assertEqual(len(await self._notes(status)), 1)

    async def test_a_database_without_the_column_is_left_alone(self):
        status = await self._status()
        await followup_notes_to_thread(self.env)
        self.assertEqual(await self._notes(status), [])
