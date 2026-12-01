# SPDX-License-Identifier: Apache-2.0
"""A database that was created on local storage, then moved to a bucket.

This is the upgrade path every existing deployment takes, and the storage-layer tests do not
cover it: those write through `filestore` directly, so they prove the backend reads and writes
correctly without ever showing that ROWS written under one backend resolve under the other.

The claim being tested is the one the whole design rests on — that the value stored in
`Attachment.filepath` is a storage KEY rather than a filesystem path, so the same row addresses
the same bytes on disk and in a bucket, and switching is a file copy with no database migration.
If that were wrong, the symptom would be a perfectly healthy database in which every document
404s, discovered after the cutover.

So these create attachments the ordinary way, copy the filestore up the way an operator would
(walk the tree, upload every key), flip the backend, and then ask the ordinary questions: can the
bytes be read, does the route still serve them, and did anything have to be rewritten.
"""

import base64
import os

from fullfinity.engine import filestore
from fullfinity.engine.base import attachment_bytes, env_ctx, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.core.tests.test_attachment import PNG_BYTES_ALT
from fullfinity.modules.core.tests.test_filestore_s3 import FakeBucket

PNG = base64.b64encode(PNG_BYTES_ALT).decode()
PDF = base64.b64encode(b"%PDF-1.4\nnot really a pdf, but distinct bytes\n").decode()


class AttachmentMigrationToS3Test(TestCase):
    """Everything here starts on local storage — the harness's default — and moves."""

    async def _attach(self, content, filename):
        Attachment = get_model("Attachment")
        attachment_id = await Attachment.create_from_file(
            file_content=content, filename=filename, is_public=True
        )
        return await Attachment.filter(id=attachment_id).first()

    async def _local_keys(self):
        """Every key currently stored on disk for this database — what a sync would carry."""
        store_id = await env_ctx.get().filestore_id()
        root = os.path.join(filestore.filestore_root(), store_id)
        keys = []
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                full = os.path.join(dirpath, name)
                keys.append(os.path.relpath(full, filestore.filestore_root()).replace(os.sep, "/"))
        return keys

    def _switch_to_bucket(self, seeded_keys=(), fallback=False):
        """Become an object-storage deployment, with `seeded_keys` already copied up."""
        from unittest import mock

        bucket = FakeBucket()
        for key in seeded_keys:
            path = os.path.join(filestore.filestore_root(), *key.split("/"))
            with open(path, "rb") as handle:
                bucket.objects[key] = handle.read()

        backend = filestore._S3Backend(
            ("test-bucket", "https://example.invalid", "auto", "key", "secret", None)
        )
        backend._client = bucket

        filestore.reset_backend_cache()
        self.addCleanup(filestore.reset_backend_cache)
        patches = [
            mock.patch.object(filestore, "backend", lambda: backend),
            mock.patch.object(
                filestore, "local_fallback",
                lambda: filestore._LocalBackend() if fallback else None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return bucket

    # -- the completed migration -------------------------------------------------------

    async def test_rows_written_on_disk_resolve_from_the_bucket_untouched(self):
        """The claim the design rests on: no row is rewritten, because the stored value was
        never a filesystem path."""
        image = await self._attach(PNG, "photo.png")
        document = await self._attach(PDF, "contract.pdf")
        stored_paths = {image.id: image.filepath, document.id: document.filepath}

        self._switch_to_bucket(seeded_keys=await self._local_keys())

        self.assertEqual(await attachment_bytes(image), PNG_BYTES_ALT)
        self.assertTrue((await attachment_bytes(document)).startswith(b"%PDF"))

        Attachment = get_model("Attachment")
        for attachment_id, path in stored_paths.items():
            row = await Attachment.filter(id=attachment_id).first()
            self.assertEqual(row.filepath, path, "the migration rewrote a row")

    async def test_the_stored_value_is_the_object_key(self):
        """Not merely 'a row still works' — the same string, in both places, unchanged."""
        attachment = await self._attach(PNG, "photo.png")
        expected = filestore.relative_path(await env_ctx.get().filestore_id(), attachment.checksum)
        self.assertEqual(attachment.filepath, expected)

        bucket = self._switch_to_bucket(seeded_keys=await self._local_keys())

        self.assertIn(attachment.filepath, bucket.objects)

    async def test_the_route_serves_a_migrated_row_by_redirect(self):
        """The user-visible half: an old row's image is now handed over by the store."""
        from fullfinity.modules.core.routes.attachment import AttachmentController

        attachment = await self._attach(PNG, "photo.png")
        self._switch_to_bucket(seeded_keys=await self._local_keys())

        class _Request:
            headers, cookies = {}, {}

        response = await AttachmentController().get_attachment_file(
            _Request(), "view", attachment.id
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(attachment.filepath, response.headers["location"])

    async def test_deleting_a_migrated_attachment_reclaims_it_from_the_bucket(self):
        """Its bytes moved; the row's idea of where they are did not — so the reclaim has to
        find them in their new home."""
        attachment = await self._attach(PDF, "contract.pdf")
        checksum = attachment.checksum
        bucket = self._switch_to_bucket(seeded_keys=await self._local_keys())

        await attachment.delete()
        await get_model("FilestoreReclaim").reclaim()

        self.assertNotIn(
            filestore.relative_path(await env_ctx.get().filestore_id(), checksum), bucket.objects
        )

    # -- the cutover itself, with the copy only part done -------------------------------

    async def test_everything_serves_while_the_copy_is_still_running(self):
        """The state a live cutover is actually in: some files up, some not, and uploads still
        arriving. Without the fallback this is where a flip serves 404s."""
        copied = await self._attach(PNG, "already-copied.png")
        in_flight = await self._attach(PDF, "still-on-disk.pdf")

        # An operator's sync got as far as the first file before the backend was switched.
        only_the_first = [
            key for key in await self._local_keys() if copied.checksum in key
        ]
        self._switch_to_bucket(seeded_keys=only_the_first, fallback=True)

        self.assertEqual(await attachment_bytes(copied), PNG_BYTES_ALT)
        self.assertTrue(
            (await attachment_bytes(in_flight)).startswith(b"%PDF"),
            "a row whose file had not been copied yet stopped resolving",
        )

    async def test_an_upload_during_the_cutover_goes_to_the_bucket(self):
        """New rows must not land on a disk the deployment is in the middle of leaving."""
        bucket = self._switch_to_bucket(fallback=True)

        fresh = await self._attach(PNG, "uploaded-mid-cutover.png")

        self.assertIn(fresh.filepath, bucket.objects)
        self.assertEqual(await attachment_bytes(fresh), PNG_BYTES_ALT)

    async def test_a_row_predating_the_fan_out_still_resolves_after_the_move(self):
        """The oldest rows on any long-lived install: written flat, before checksum bucketing.
        Their key is the pre-fan-out one, and it has to keep resolving in the bucket too."""
        attachment = await self._attach(PDF, "ancient.pdf")
        store_id = await env_ctx.get().filestore_id()
        legacy_key = filestore.legacy_flat_key(store_id, attachment.checksum)

        # Put the file where such a row's bytes would be, and point the row at it.
        content = await filestore.read_bytes(store_id, attachment.checksum)
        legacy_path = os.path.join(filestore.filestore_root(), *legacy_key.split("/"))
        os.makedirs(os.path.dirname(legacy_path), exist_ok=True)
        with open(legacy_path, "wb") as handle:
            handle.write(content)
        os.remove(filestore.sharded_path(store_id, attachment.checksum))
        await attachment.update(filepath=legacy_key)

        bucket = self._switch_to_bucket(seeded_keys=[legacy_key])

        self.assertIn(legacy_key, bucket.objects)
        row = await get_model("Attachment").filter(id=attachment.id).first()
        self.assertTrue((await attachment_bytes(row)).startswith(b"%PDF"))
