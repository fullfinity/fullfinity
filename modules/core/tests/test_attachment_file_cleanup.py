# SPDX-License-Identifier: Apache-2.0
"""Deleting an attachment must reclaim its bytes — unless something else still needs them.

The filestore is content-addressed, so the file behind an attachment is shared by every row
with the same checksum. `Attachment.delete` therefore has to unlink only when the row it is
removing was the last user. Getting that refcount wrong is invisible from the app either way:
too eager and an unrelated record's image disappears, too shy and the bytes stay on disk
forever with no row pointing at them and nothing to ever find them again.

These pin all three cases, including the one an ordinary `File` field produces — where the
attachment carries model/record/field — because that is nearly every attachment in the system
(a company logo, an avatar, a product image) and it is the case a self-inclusive count can
silently exclude.

The unlink is DEFERRED: deleting a row queues its checksum and the reclaim sweep does the work,
so the bytes cannot be destroyed by a transaction that then rolls back. These therefore delete,
run the sweep, and only then look at the filestore — which is the sequence production runs.
"""

import base64
import os

from fullfinity.engine import filestore
from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase

PNG_A = base64.b64encode(
    base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
).decode()
# Distinct bytes, so a distinct checksum and a distinct file on disk.
PNG_B = base64.b64encode(
    base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
).decode()


_MISSING = object()


class TestAttachmentFileCleanup(TestCase):
    def _set_config(self, key, value):
        """Temporarily override a global config key, restored after the test."""
        from fullfinity.engine import config

        original = config.GLOBAL_CONFIG.get(key, _MISSING)
        config.GLOBAL_CONFIG[key] = value

        def restore():
            if original is _MISSING:
                config.GLOBAL_CONFIG.pop(key, None)
            else:
                config.GLOBAL_CONFIG[key] = original

        self.addCleanup(restore)

    async def _backdate(self, checksum, minutes):
        """Age the queue row, the way waiting would. Written by SQL because `created_date` is a
        system field the ORM stamps rather than accepts — the table is the model name lowercased,
        and a rename would be a schema change the gate stops before it reaches here."""
        await env_ctx.get().conn.execute(
            "UPDATE filestorereclaim SET created_date = created_date - ($1 || ' minutes')::interval"
            " WHERE checksum = $2",
            str(minutes), checksum,
        )

    async def _reclaim(self):
        """Run the sweep that a cron runs every quarter hour in production."""
        await get_model("FilestoreReclaim").reclaim()

    async def _path(self, checksum):
        return filestore.existing_path(await env_ctx.get().filestore_id(), checksum)

    async def _attach(self, content, **placement):
        """Create an attachment and return (record, on-disk path)."""
        Attachment = get_model("Attachment")
        attachment_id = await Attachment.create_from_file(
            file_content=content, filename="pixel.png", **placement
        )
        attachment = await Attachment.filter(id=attachment_id).first()
        path = await self._path(attachment.checksum)
        self.assertIsNotNone(path, "the upload did not reach the filestore")
        return attachment, path

    async def test_deleting_a_field_attachment_removes_its_file(self):
        """The shape every `File` field creates: model + record + field are all set."""
        attachment, path = await self._attach(PNG_A, model="Company", record=1, field="image")
        self.assertTrue(os.path.exists(path))

        await attachment.delete()
        await self._reclaim()

        self.assertFalse(
            os.path.exists(path),
            f"the bytes survived the row that owned them: {path}",
        )

    async def test_deleting_an_unplaced_attachment_removes_its_file(self):
        """The control: same thing with no model/record/field placement."""
        attachment, path = await self._attach(PNG_B)
        self.assertTrue(os.path.exists(path))

        await attachment.delete()
        await self._reclaim()

        self.assertFalse(os.path.exists(path), f"the bytes survived: {path}")

    async def test_a_file_shared_by_another_row_is_kept(self):
        """Content addressing means one file can back many rows — the last one out unlinks it."""
        first, path = await self._attach(PNG_A, model="Company", record=1, field="image")
        second, second_path = await self._attach(PNG_A, model="Contact", record=2, field="image")
        # Same bytes, so the same file: this is the sharing the refcount exists to protect.
        self.assertEqual(path, second_path)

        await first.delete()
        await self._reclaim()

        self.assertTrue(os.path.exists(path), "deleting one of two users unlinked the shared file")

        await second.delete()
        await self._reclaim()

        self.assertFalse(os.path.exists(path), "the last user did not unlink the file")

    async def test_deleting_both_users_at_once_still_unlinks(self):
        """Both rows go in ONE call — neither may count the other as a reason to keep the file.

        The rows are removed after the per-record pass, so a check that excludes only "me"
        sees its co-deletee as a live user and leaves the file behind with nothing pointing
        at it. Sequential deletes never reach this path, which is why it needs its own test.
        """
        first, path = await self._attach(PNG_A, model="Company", record=1, field="image")
        second, _ = await self._attach(PNG_A, model="Contact", record=2, field="image")

        await get_model("Attachment").delete([first, second])
        await self._reclaim()

        self.assertFalse(os.path.exists(path), f"a batch delete orphaned the file: {path}")

    async def test_deleting_touches_no_bytes_until_the_sweep_runs(self):
        """This is what makes deletion atomic, and it is the whole reason for the queue.

        The unlink used to happen inline, before the transaction committed — so anything that
        rolled it back (a later constraint, a failing hook, a deadlock retry) left the row alive
        and its file destroyed. Nothing detects that; it surfaces much later as a record whose
        document 404s. Because the delete now only ENQUEUES, and the queue row is written in the
        same transaction, a rollback takes the intent with it and the bytes were never touched.

        It also keeps a request off the storage backend: on local disk an unlink is microseconds,
        but against a bucket it is a round trip the user waits on, and one the deletion fails
        outright on if the store is unreachable.
        """
        attachment, path = await self._attach(PNG_A, model="Company", record=1, field="image")
        Reclaim = get_model("FilestoreReclaim")
        checksum = attachment.checksum

        await attachment.delete()

        self.assertTrue(
            os.path.exists(path),
            "the bytes were destroyed during the transaction, so a rollback could not undo it",
        )
        self.assertEqual(
            await Reclaim.filter(checksum=checksum).count(), 1,
            "the delete left nothing queued, so the bytes would never be reclaimed",
        )

        await self._reclaim()

        self.assertFalse(os.path.exists(path), "the sweep did not reclaim the bytes")
        self.assertEqual(await Reclaim.filter(checksum=checksum).count(), 0,
                         "the queue row outlived the work it described")

    async def test_the_sweep_spares_bytes_that_came_back_into_use(self):
        """Content is addressed by hash, so between the delete and the sweep somebody can upload
        a byte-identical file and get a live row pointing at the same key. Asking again at the
        moment of deletion is what stops the sweep taking a file that is in use — a race the
        inline version had and could not see."""
        attachment, path = await self._attach(PNG_A, model="Company", record=1, field="image")

        await attachment.delete()
        # The same bytes arrive again before the sweep gets to them.
        await self._attach(PNG_A, model="Contact", record=2, field="image")
        await self._reclaim()

        self.assertTrue(os.path.exists(path), "the sweep deleted a file a live row still uses")

    async def test_the_grace_window_holds_bytes_a_restore_could_still_ask_for(self):
        """With a grace window configured, a just-deleted file survives the sweep.

        This is what makes a database restorable independently of its files: restore to an hour
        ago and the database asks for what it referenced THEN. Reclaiming on the usual quarter-
        hour rhythm would already have taken those bytes, and the restore would serve rows whose
        documents 404. The queue row waits instead.
        """
        attachment, path = await self._attach(PNG_A, model="Company", record=1, field="image")
        checksum = attachment.checksum
        self._set_config("FILESTORE_RECLAIM_GRACE_MINUTES", 60)

        await attachment.delete()
        await self._reclaim()

        self.assertTrue(os.path.exists(path),
                        "the sweep took bytes still inside the window a restore can reach")
        self.assertEqual(
            await get_model("FilestoreReclaim").filter(checksum=checksum).count(), 1,
            "the queue row was dropped, so the bytes would never be reclaimed at all",
        )

    async def test_the_grace_window_expires(self):
        """It defers the work, it does not cancel it — past the window the bytes go."""
        attachment, path = await self._attach(PNG_A, model="Company", record=1, field="image")
        checksum = attachment.checksum
        self._set_config("FILESTORE_RECLAIM_GRACE_MINUTES", 60)

        await attachment.delete()
        await self._backdate(checksum, 61)
        await self._reclaim()

        self.assertFalse(os.path.exists(path), "the sweep never reclaimed the bytes")
        self.assertEqual(await get_model("FilestoreReclaim").filter(checksum=checksum).count(), 0,
                         "the queue row outlived the work it described")

    async def test_no_window_reclaims_immediately(self):
        """The default is unchanged behaviour — a deployment that backs its files and database up
        together cannot rewind one against the other, so it has nothing to protect against."""
        attachment, path = await self._attach(PNG_A, model="Company", record=1, field="image")

        await attachment.delete()
        await self._reclaim()

        self.assertFalse(os.path.exists(path), "the default sweep should reclaim at once")

    async def test_a_user_deleting_an_attachment_queues_its_bytes(self):
        """The queue is the system's bookkeeping, not the user's: its ACL grants create to no
        group, so a delete run with the user's own permissions (replacing or clearing a file
        field) must still be able to queue the bytes it frees. The suite's ambient elevation
        hid this, so the delete runs as a real role here."""
        attachment, path = await self._attach(PNG_B, model="Company", record=1, field="image")
        checksum = attachment.checksum

        async with self.act_as_role("core_admin"):
            await get_model("Attachment").filter(id=attachment.id).delete()

        queued = await get_model("FilestoreReclaim").filter(checksum=checksum).all()
        self.assertTrue(queued, "deleting the attachment did not queue its bytes for reclamation")
