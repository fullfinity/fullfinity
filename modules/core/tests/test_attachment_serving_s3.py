# SPDX-License-Identifier: Apache-2.0
"""Serving an attachment when its bytes live in object storage.

Everything else about the S3 backend is tested one layer down, against the storage seam. This
is the layer above it — the route a browser actually hits — and it behaves *differently* per
backend rather than merely reading from somewhere else: on local disk the application sends the
file, and against a bucket it answers with a short-lived redirect so the bytes never travel
through a worker at all.

That difference is where the things a storage test cannot see live. Once the client is
redirected, the STORE writes the response, so the download filename, the inline-vs-attachment
choice and the caching policy have to be carried into the signed URL or they silently revert to
whatever the object was stored with. And the redirect must never point at an object that is not
there — an object store signs a URL for any key, and the visitor follows it to a 404 with
nothing able to intervene.

`tests/filestore_s3_e2e.py` proves the other half against a real endpoint: that such a URL is
fetchable over HTTP and that the headers survive the round trip.
"""

import base64

from fullfinity.engine import filestore
from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.core.tests.test_attachment import PNG_BYTES_ALT
from fullfinity.modules.core.tests.test_filestore_s3 import FakeBucket

# A COMPLETE, decodable image — the one the attachment tests already keep for this reason. The
# 1x1 PNG used elsewhere in the suite is truncated: Pillow refuses it, the route logs and falls
# back to the original, and a thumbnail assertion written against it tests nothing.
PNG = base64.b64encode(PNG_BYTES_ALT).decode()


class _Request:
    """The route only reaches `request` for an attachment it must authenticate; a public one
    is served before that, which is the path under test here."""

    headers: dict = {}
    cookies: dict = {}


class AttachmentServingTest(TestCase):
    async def _attachment(self, *, public=True, name="pixel.png"):
        Attachment = get_model("Attachment")
        attachment_id = await Attachment.create_from_file(
            file_content=PNG, filename=name, is_public=public
        )
        return await Attachment.filter(id=attachment_id).first()

    def _controller(self):
        from fullfinity.modules.core.routes.attachment import AttachmentController

        return AttachmentController()

    async def _use_bucket(self, attachment):
        """Move this attachment's bytes into a stand-in bucket and switch the backend to it.

        The row is untouched — the key it stores addresses the file in either place, which is
        the property that makes the switch a deployment choice rather than a migration.
        """
        from unittest import mock

        store_id = await env_ctx.get().filestore_id()
        content = await filestore.read_bytes(store_id, attachment.checksum)
        self.assertIsNotNone(content, "the upload never reached local storage")

        bucket = FakeBucket()
        backend = filestore._S3Backend(
            ("test-bucket", "https://example.invalid", "auto", "key", "secret", "virtual")
        )
        backend._client = bucket
        bucket.objects[filestore.relative_path(store_id, attachment.checksum)] = content

        filestore.reset_backend_cache()
        self.addCleanup(filestore.reset_backend_cache)
        patch = mock.patch.object(filestore, "backend", lambda: backend)
        patch.start()
        self.addCleanup(patch.stop)
        return bucket

    # -- local storage: the application sends the file ---------------------------------

    async def test_local_storage_serves_the_file_itself(self):
        attachment = await self._attachment()

        response = await self._controller().get_attachment_file(
            _Request(), "view", attachment.id
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, attachment.mimetype)

    # -- object storage: the client is redirected --------------------------------------

    async def test_object_storage_redirects_instead_of_sending_bytes(self):
        """The whole point of the backend: an image never travels through a worker."""
        attachment = await self._attachment()
        bucket = await self._use_bucket(attachment)

        response = await self._controller().get_attachment_file(
            _Request(), "view", attachment.id
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(
            filestore.relative_path(await env_ctx.get().filestore_id(), attachment.checksum),
            response.headers["location"],
        )
        self.assertEqual(len(bucket.signed), 1, "the URL was not signed exactly once")

    async def test_the_redirect_carries_the_policy_the_application_chose(self):
        """Once redirected, the STORE writes the response — so anything this application
        decided about the response has to travel in the signed URL."""
        attachment = await self._attachment(name="Invoice Jun 24, 2026.pdf")
        bucket = await self._use_bucket(attachment)

        await self._controller().get_attachment_file(_Request(), "download", attachment.id)

        params = bucket.signed[-1]
        self.assertIn("attachment", params["ResponseContentDisposition"])
        self.assertIn("Invoice Jun 24, 2026.pdf", params["ResponseContentDisposition"])
        self.assertEqual(params["ResponseContentType"], attachment.mimetype)
        self.assertTrue(params["ResponseCacheControl"])

    async def test_a_public_file_may_be_cached_by_a_shared_cache(self):
        """A product photo is the same picture for everyone; a private file is not, or one
        user's signed URL would be handed to the next."""
        public = await self._attachment(public=True)
        await self._use_bucket(public)
        response = await self._controller().get_attachment_file(_Request(), "view", public.id)
        self.assertTrue(response.headers["cache-control"].startswith("public"))

    async def test_the_redirect_never_outlives_the_url_it_points_at(self):
        """A cached redirect to an expired signature is a broken image with no way to recover."""
        from fullfinity.modules.core.routes.attachment import _REDIRECT_TTL

        attachment = await self._attachment()
        bucket = await self._use_bucket(attachment)

        response = await self._controller().get_attachment_file(
            _Request(), "view", attachment.id
        )

        self.assertIn(f"max-age={_REDIRECT_TTL}", response.headers["cache-control"])
        self.assertLessEqual(bucket.signed[-1]["ExpiresIn"], _REDIRECT_TTL)

    async def test_a_row_with_no_stored_bytes_at_all_is_a_404(self):
        """Nothing to point at, so nothing is signed."""
        from fastapi import HTTPException

        attachment = await self._attachment()
        bucket = await self._use_bucket(attachment)
        await attachment.update(checksum=None)
        attachment = await get_model("Attachment").filter(id=attachment.id).first()

        with self.assertRaises(HTTPException) as raised:
            await self._controller().get_attachment_file(_Request(), "view", attachment.id)
        self.assertEqual(raised.exception.status_code, 404)
        self.assertEqual(bucket.signed, [], "a URL was signed for a row with no content")

    async def test_the_store_is_left_to_answer_for_a_key_it_does_not_hold(self):
        """A deliberate trade, and the reason it is recorded here rather than left implicit.

        Confirming an object exists before redirecting to it costs a lookup on EVERY image on
        EVERY page — the exact round trip the redirect exists to avoid. The row's stored key is
        the key its bytes were written under, so when the two agree there is nothing a lookup
        could discover except that something has gone wrong outside this request. The visitor
        gets a broken image either way; this way the healthy case is not slowed down to detect
        the broken one.

        The migration window is the exception, and it IS checked there: during a copy the object
        may legitimately be absent from the bucket and present on disk, so answering "no URL"
        is what lets the application serve it instead."""
        attachment = await self._attachment()
        bucket = await self._use_bucket(attachment)
        bucket.objects.clear()

        response = await self._controller().get_attachment_file(
            _Request(), "view", attachment.id
        )

        self.assertEqual(response.status_code, 302)

    # -- a cloned database -------------------------------------------------------------

    async def test_a_cloned_databases_rows_resolve_to_its_own_copy(self):
        """A clone's rows are its source's, copied verbatim, so every one of them carries the
        key it was written under in the SOURCE database — while the bytes this database owns
        sit under its own prefix. The route computes the key from the database it is serving,
        which is the only thing still true after a clone.

        Worth pinning at this layer rather than at the storage seam: the route builds its own
        key and does not call the seam's resolver, so a storage test that clones and reads
        proves nothing about what a browser gets.
        """
        attachment = await self._attachment()
        bucket = await self._use_bucket(attachment)
        store_id = await env_ctx.get().filestore_id()
        await attachment.update(
            filepath=filestore.relative_path("golden", attachment.checksum)
        )
        attachment = await get_model("Attachment").filter(id=attachment.id).first()

        response = await self._controller().get_attachment_file(
            _Request(), "view", attachment.id
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(
            filestore.relative_path(store_id, attachment.checksum),
            response.headers["location"],
        )
        self.assertNotIn("golden/", response.headers["location"])
        self.assertEqual(len(bucket.signed), 1)

    async def test_a_disagreeing_row_is_probed_once_and_then_remembered(self):
        """EVERY row in a clone disagrees, so an unmemoised probe would be a network round trip
        for every image on every page, for the life of the clone."""
        from unittest import mock

        attachment = await self._attachment()
        await self._use_bucket(attachment)
        await attachment.update(
            filepath=filestore.relative_path("golden", attachment.checksum)
        )
        attachment = await get_model("Attachment").filter(id=attachment.id).first()

        probed = []
        real = filestore.key_exists

        async def counting(key):
            probed.append(key)
            return await real(key)

        with mock.patch.object(filestore, "key_exists", counting):
            for _ in range(3):
                await self._controller().get_attachment_file(
                    _Request(), "view", attachment.id
                )

        self.assertEqual(len(probed), 1, f"probed the store {len(probed)} times, not once")

    # -- derived renditions ------------------------------------------------------------

    async def test_a_thumbnail_is_derived_into_the_bucket_and_redirected_to(self):
        """The rendition is stored where the source is, not on the worker's disk — otherwise
        every node re-derives it onto storage that may not outlive the request."""
        attachment = await self._attachment()
        bucket = await self._use_bucket(attachment)
        expected = filestore.thumb_key(await env_ctx.get().filestore_id(), attachment.checksum, 64)

        response = await self._controller().get_attachment_file(
            _Request(), "view", attachment.id, s=64
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(expected, bucket.objects, "the rendition was not stored in the bucket")
        self.assertIn(expected, response.headers["location"])
        self.assertEqual(bucket.signed[-1]["ResponseContentType"], "image/webp")

    async def test_a_second_request_reuses_the_rendition(self):
        """Deriving costs a decode and a re-encode; doing it per request would pay that for
        every image on every page load."""
        attachment = await self._attachment()
        bucket = await self._use_bucket(attachment)

        await self._controller().get_attachment_file(_Request(), "view", attachment.id, s=64)
        stored = dict(bucket.objects)

        await self._controller().get_attachment_file(_Request(), "view", attachment.id, s=64)

        self.assertEqual(bucket.objects, stored, "the rendition was derived a second time")
