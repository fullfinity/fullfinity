# SPDX-License-Identifier: Apache-2.0
"""The object-storage backend, against an in-memory stand-in for the bucket.

The seam these exercise is what lets storage be a deployment choice: `relative_path` produces
one string that is a path under `FILESTORE_PATH` on disk AND an object key in a bucket, so the
value stored on an Attachment row means the same thing either way and switching backends is
not a data migration.

The stand-in implements the S3 API surface this backend actually calls, so the code under test
is the real `_S3Backend` — its key handling, its legacy fallback, its pagination and its
cleanup — rather than a mock of it. What it deliberately cannot cover is provider behaviour
(signature quirks, checksum headers, addressing style); that needs a real endpoint, which is
what running against MinIO is for.

**S3-compatible, not AWS.** Nothing here may grow an AWS-only assumption — our own hosting
does not run on AWS, so an AWS-only filestore is one this product could not use itself.
"""

import os
import tempfile
import threading
from unittest import mock

from fullfinity.engine import filestore
from fullfinity.engine.testing import TestCase

CHECKSUM = "abcdef" + "0" * 58
OTHER = "beef" + "1" * 60
LEGACY = "1" * 64


class FakeBucket:
    """The S3 operations `_S3Backend` calls, over a dict. Raises the way botocore does."""

    def __init__(self):
        self.objects: "dict[str, bytes]" = {}
        self.signed: "list[dict]" = []
        self.delete_calls = 0
        self.copy_calls = 0
        #: Set to N to make the copy after the Nth one fail, for the cleanup path.
        self.fail_copy_after = None
        self._lock = threading.Lock()

    # -- the error type the backend catches -------------------------------------------
    @staticmethod
    def _missing():
        from botocore.exceptions import ClientError

        return ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self._missing()
        return {"ContentLength": len(self.objects[Key])}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self._missing()
        return {"Body": _Body(self.objects[Key])}

    def put_object(self, Bucket, Key, Body):
        self.objects[Key] = Body

    def delete_object(self, Bucket, Key):
        # Idempotent, exactly like the real API: deleting a key that is not there SUCCEEDS.
        # This fake used to raise, which is what let a bug through — `remove` treated the
        # "failure" as its signal to try the pre-fan-out key, so against a real store it never
        # tried, and legacy objects were never deleted while the call reported success.
        self.objects.pop(Key, None)

    def delete_objects(self, Bucket, Delete):
        self.delete_calls += 1
        for entry in Delete["Objects"]:
            self.objects.pop(entry["Key"], None)

    def copy_object(self, CopySource, Bucket, Key):
        # Called from several threads at once, hence the lock.
        with self._lock:
            if self.fail_copy_after is not None and self.copy_calls >= self.fail_copy_after:
                raise RuntimeError("copy failed")
            self.copy_calls += 1
            self.objects[Key] = self.objects[CopySource["Key"]]

    def list_objects_v2(self, Bucket, Prefix, MaxKeys=None):
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        if MaxKeys:
            keys = keys[:MaxKeys]
        return {"Contents": [self._entry(k) for k in keys]} if keys else {}

    def _entry(self, key):
        # A listing carries the size, which is how the backend knows whether an object needs
        # copying in parts.
        return {"Key": key, "Size": len(self.objects[key])}

    def get_paginator(self, name):
        return _Paginator(self)

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.signed.append({**Params, "ExpiresIn": ExpiresIn})
        return f"https://bucket.example/{Params['Key']}?sig=x&expires={ExpiresIn}"


class _Body:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


class _Paginator:
    def __init__(self, bucket):
        self._bucket = bucket

    def paginate(self, Bucket, Prefix):
        keys = sorted(k for k in self._bucket.objects if k.startswith(Prefix))
        # Two pages, so a backend that reads only the first is caught.
        half = max(1, len(keys) // 2)
        for chunk in (keys[:half], keys[half:]):
            yield {"Contents": [self._bucket._entry(k) for k in chunk]} if chunk else {}


class S3FilestoreTest(TestCase):
    async def setUp(self):
        await super().setUp()
        # The confirmed-key memo is per-process, so a test that writes into one bucket must
        # not be answered from the previous test's.
        filestore.reset_backend_cache()
        self.addCleanup(filestore.reset_backend_cache)
        self.bucket = FakeBucket()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        backend = filestore._S3Backend(
            ("test-bucket", "https://example.invalid", "auto", "key", "secret", "virtual")
        )
        # `_client` is a cached_property, so assigning it means boto3 is never imported and
        # no network client is ever built.
        backend._client = self.bucket

        patches = [
            mock.patch.object(filestore, "backend", lambda: backend),
            mock.patch.object(filestore, "filestore_root", lambda: self.tmp.name),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.backend = backend

    # -- the key scheme ---------------------------------------------------------------

    async def test_the_object_key_is_the_value_stored_on_the_row(self):
        """One string, two meanings — which is what makes the backend swappable."""
        key = await filestore.write_bytes("db1", CHECKSUM, b"hello")
        self.assertEqual(key, filestore.relative_path("db1", CHECKSUM))
        self.assertEqual(key, "db1/ab/cd/" + CHECKSUM)
        self.assertIn(key, self.bucket.objects)

    async def test_round_trip(self):
        await filestore.write_bytes("db1", CHECKSUM, b"hello")
        self.assertEqual(await filestore.read_bytes("db1", CHECKSUM), b"hello")
        self.assertTrue(await filestore.exists("db1", CHECKSUM))

    async def test_missing_bytes_read_as_none_rather_than_raising(self):
        self.assertIsNone(await filestore.read_bytes("db1", CHECKSUM))
        self.assertFalse(await filestore.exists("db1", CHECKSUM))

    async def test_a_pre_fan_out_key_still_resolves(self):
        """A filestore copied up from disk before the fan-out keeps working unmigrated."""
        self.bucket.objects[filestore.legacy_flat_key("db1", LEGACY)] = b"old"
        self.assertEqual(await filestore.read_bytes("db1", LEGACY), b"old")
        self.assertTrue(await filestore.exists("db1", LEGACY))

    async def test_deleting_removes_the_pre_fan_out_copy_too(self):
        """Both candidate keys go, always. Trying one and falling back only if it "failed"
        works on a filesystem and silently does not in a bucket, where deleting a key that is
        not there succeeds — so the legacy object survived and the call said otherwise."""
        self.bucket.objects[filestore.legacy_flat_key("db1", LEGACY)] = b"old"

        await filestore.remove("db1", LEGACY)

        self.assertEqual(self.bucket.objects, {})
        self.assertFalse(await filestore.exists("db1", LEGACY))

    async def test_the_flat_to_sharded_migration_does_not_rewrite_a_bucket(self):
        """The fan-out answers an ext4 directory limit. A bucket has no such thing, and
        rewriting every key to chase one would be a long, pointless, expensive no-op."""
        self.bucket.objects[filestore.legacy_flat_key("db1", LEGACY)] = b"old"
        self.assertEqual(filestore.migrate_flat_to_sharded("db1"), 0)
        self.assertIn(filestore.legacy_flat_key("db1", LEGACY), self.bucket.objects)

    async def test_removing_leaves_nothing_behind_and_is_idempotent(self):
        await filestore.write_bytes("db1", CHECKSUM, b"hello")

        await filestore.remove("db1", CHECKSUM)
        self.assertFalse(await filestore.exists("db1", CHECKSUM))
        await filestore.remove("db1", CHECKSUM)  # again: must not raise
        self.assertFalse(await filestore.exists("db1", CHECKSUM))

    async def test_removing_many_files_takes_one_request(self):
        """Deleting a record deletes every attachment on it at once. One round trip per file,
        inside the user's request, is a cost the local backend never had."""
        checksums = [f"{i:064x}" for i in range(30)]
        for checksum in checksums:
            await filestore.write_bytes("db1", checksum, b"x")
        self.bucket.delete_calls = 0

        await filestore.remove_many("db1", checksums)

        self.assertEqual(self.bucket.objects, {})
        self.assertEqual(self.bucket.delete_calls, 1)

    # -- serving ----------------------------------------------------------------------

    async def test_a_url_carries_the_headers_the_app_chose(self):
        """Once the client is redirected, the STORE writes the response — so the filename,
        the inline/attachment choice and the cache policy have to travel in the signed URL
        or they silently revert to whatever the object was stored with."""
        await filestore.write_bytes("db1", CHECKSUM, b"hello")
        url = await filestore.url_for(
            "db1",
            CHECKSUM,
            expires=900,
            filename="Invoice Jun 24, 2026.pdf",
            mimetype="application/pdf",
            disposition="attachment",
            cache_control="private, max-age=60",
        )
        self.assertTrue(url.startswith("https://bucket.example/db1/ab/cd/"))
        params = self.bucket.signed[-1]
        self.assertEqual(params["ResponseContentType"], "application/pdf")
        self.assertEqual(
            params["ResponseContentDisposition"],
            'attachment; filename="Invoice Jun 24, 2026.pdf"',
        )
        self.assertEqual(params["ResponseCacheControl"], "private, max-age=60")
        self.assertEqual(params["ExpiresIn"], 900)

    async def test_a_url_points_at_the_legacy_key_when_that_is_where_the_bytes_are(self):
        self.bucket.objects[filestore.legacy_flat_key("db1", LEGACY)] = b"old"
        url = await filestore.url_for("db1", LEGACY)
        self.assertEqual(self.bucket.signed[-1]["Key"], "db1/" + LEGACY)
        self.assertIn(LEGACY, url)

    async def test_no_local_path_is_offered_for_a_remote_object(self):
        """`local_path_for_key` is how the serving path hands a file to the web server. A
        backend that answered it for a remote object would serve a file nobody staged."""
        await filestore.write_bytes("db1", CHECKSUM, b"hello")
        key = filestore.relative_path("db1", CHECKSUM)
        self.assertIsNone(await filestore.local_path_for_key(key))

    async def test_no_local_path_is_ever_staged_for_a_remote_object(self):
        """There is no staging path, on purpose. Serving redirects, and every consumer that
        wants the file takes bytes — so a temp copy here would be one nobody deletes."""
        await filestore.write_bytes("db1", CHECKSUM, b"hello")
        self.assertIsNone(await self.backend.local_file(filestore.relative_path("db1", CHECKSUM)))
        self.assertFalse(os.listdir(self.tmp.name), "nothing may be written to local disk")

    # -- database lifecycle -----------------------------------------------------------

    async def test_a_new_database_name_is_free_until_something_is_stored(self):
        self.assertFalse(await filestore.has_stored_files("db1"))
        await filestore.initialise_database_files("db1")
        # No placeholder object: a bucket has no empty containers, and inventing one would
        # leave a phantom file in every listing.
        self.assertEqual(self.bucket.objects, {})
        self.assertFalse(await filestore.has_stored_files("db1"))
        await filestore.write_bytes("db1", CHECKSUM, b"hello")
        self.assertTrue(await filestore.has_stored_files("db1"))

    async def test_dropping_a_database_takes_only_its_own_prefix(self):
        await filestore.write_bytes("db1", CHECKSUM, b"a")
        await filestore.write_bytes("db1", OTHER, b"b")
        await filestore.write_key(filestore.thumb_key("db1", CHECKSUM, 128), b"thumb")
        await filestore.write_bytes("db2", CHECKSUM, b"a")

        await filestore.delete_database_files("db1")

        self.assertEqual(
            sorted(self.bucket.objects), [filestore.relative_path("db2", CHECKSUM)]
        )

    async def test_a_prefix_named_like_another_is_not_swept_up(self):
        """`db1` must not take `db10` with it — the guard is the trailing separator."""
        await filestore.write_bytes("db1", CHECKSUM, b"a")
        await filestore.write_bytes("db10", CHECKSUM, b"b")
        await filestore.delete_database_files("db1")
        self.assertEqual(
            sorted(self.bucket.objects), [filestore.relative_path("db10", CHECKSUM)]
        )

    async def test_removing_a_file_takes_its_derived_renditions_with_it(self):
        """Renditions are addressed by the SOURCE checksum, so once the source is gone nothing
        can ever name them again — they used to accumulate for the life of the tenant."""
        await filestore.write_bytes("db1", CHECKSUM, b"image")
        for size in (64, 256):
            await filestore.write_key(filestore.thumb_key("db1", CHECKSUM, size), b"webp")

        await filestore.remove("db1", CHECKSUM)

        self.assertEqual(self.bucket.objects, {})

    async def test_every_stored_file_can_be_enumerated_for_backup(self):
        """A backup has to find files at any depth. `list_prefix` is one level — it exists for
        the clone markers — so a backup built on it would archive the buckets and no files."""
        await filestore.write_bytes("db1", CHECKSUM, b"a")
        await filestore.write_bytes("db1", OTHER, b"b")
        await filestore.write_key(filestore.thumb_key("db1", CHECKSUM, 64), b"thumb")
        await filestore.write_key("db1/import_tmp/session.jsonl", b"scratch")

        keys = await filestore.all_keys("db1")

        self.assertIn(filestore.relative_path("db1", CHECKSUM), keys)
        self.assertIn(filestore.relative_path("db1", OTHER), keys)
        self.assertIn(filestore.thumb_key("db1", CHECKSUM, 64), keys)
        self.assertNotIn("db1/import_tmp/session.jsonl", keys,
                         "node-local import scratch must not travel in a backup")

    async def test_enumeration_does_not_cross_into_another_database(self):
        await filestore.write_bytes("db1", CHECKSUM, b"a")
        await filestore.write_bytes("db10", CHECKSUM, b"b")
        self.assertEqual(await filestore.all_keys("db1"),
                         [filestore.relative_path("db1", CHECKSUM)])

    # -- cloning ----------------------------------------------------------------------

    async def test_a_clone_gets_its_own_copy_of_every_file(self):
        """The invariant the rest of the system rests on: a database's files live under its own
        prefix. A clone that instead read through its source's would be a second answer to
        "where are this database's files", and everything that builds a key for itself — the
        attachment route, backup, reclaim — would have to be taught about it or be quietly
        wrong."""
        for i in range(20):
            await filestore.write_bytes("tmpl", f"{i:064x}", f"seed{i}".encode())

        self.assertTrue(await filestore.clone_database_files("tmpl", "visitor"))

        for i in range(20):
            self.assertIn(filestore.relative_path("visitor", f"{i:064x}"), self.bucket.objects)
        # And therefore its backup carries them: `all_keys` enumerates one prefix, so a clone
        # that read through its source's would archive an incomplete filestore while reporting
        # a confident file count.
        self.assertEqual(len(await filestore.all_keys("visitor")), 20)

    async def test_a_clone_reads_the_files_it_was_given(self):
        await filestore.write_bytes("tmpl", CHECKSUM, b"seeded")
        await filestore.clone_database_files("tmpl", "visitor")

        self.assertEqual(await filestore.read_bytes("visitor", CHECKSUM), b"seeded")
        self.assertTrue(await filestore.exists("visitor", CHECKSUM))

    async def test_a_clone_of_a_clone_carries_everything_forward(self):
        await filestore.write_bytes("a", CHECKSUM, b"root")
        await filestore.clone_database_files("a", "b")
        await filestore.clone_database_files("b", "c")

        self.assertEqual(await filestore.read_bytes("c", CHECKSUM), b"root")

    async def test_a_clone_writes_only_into_its_own_prefix(self):
        await filestore.write_bytes("tmpl", CHECKSUM, b"seeded")
        await filestore.clone_database_files("tmpl", "visitor")

        await filestore.write_bytes("visitor", OTHER, b"uploaded")

        self.assertIn(filestore.relative_path("visitor", OTHER), self.bucket.objects)
        self.assertIsNone(await filestore.read_bytes("tmpl", OTHER))

    async def test_a_clone_deleting_a_file_leaves_the_source_alone(self):
        await filestore.write_bytes("tmpl", CHECKSUM, b"seeded")
        await filestore.clone_database_files("tmpl", "visitor")

        await filestore.remove("visitor", CHECKSUM)

        self.assertEqual(await filestore.read_bytes("tmpl", CHECKSUM), b"seeded")

    async def test_a_signed_url_points_at_the_clones_own_prefix(self):
        await filestore.write_bytes("tmpl", CHECKSUM, b"seeded")
        await filestore.clone_database_files("tmpl", "visitor")

        await filestore.url_for("visitor", CHECKSUM)

        self.assertEqual(self.bucket.signed[-1]["Key"],
                         filestore.relative_path("visitor", CHECKSUM))

    async def test_a_source_can_be_dropped_while_its_clone_is_live(self):
        """Drop order between a source and its clones does not matter — which is what lets a
        golden template be rebuilt at deploy time while sessions cloned from it are still
        running, and what makes this backend behave like local disk."""
        await filestore.write_bytes("tmpl", CHECKSUM, b"seeded")
        await filestore.clone_database_files("tmpl", "visitor")

        await filestore.delete_database_files("tmpl")

        self.assertEqual(await filestore.read_bytes("visitor", CHECKSUM), b"seeded")

    async def test_dropping_a_clone_leaves_the_source_alone(self):
        await filestore.write_bytes("tmpl", CHECKSUM, b"seeded")
        await filestore.clone_database_files("tmpl", "visitor")

        await filestore.delete_database_files("visitor")

        self.assertEqual(await filestore.read_bytes("tmpl", CHECKSUM), b"seeded")
        self.assertEqual([k for k in self.bucket.objects if k.startswith("visitor/")], [])

    async def test_a_clone_gets_the_sources_derived_renditions(self):
        """Renditions derive from content, so the source's are byte-identical to the ones the
        clone would produce. Carrying them over beats decoding and re-encoding the same picture
        once per visitor."""
        suffix = filestore.thumb_suffix(CHECKSUM, 64)
        await filestore.write_bytes("tmpl", CHECKSUM, b"seeded")
        await filestore.write_key(f"tmpl/{suffix}", b"thumb")
        await filestore.clone_database_files("tmpl", "visitor")

        self.assertEqual(await filestore.find_derived("visitor", suffix), f"visitor/{suffix}")

    async def test_a_rendition_nothing_has_derived_is_not_invented(self):
        await filestore.clone_database_files("tmpl", "visitor")
        self.assertIsNone(await filestore.find_derived("visitor", filestore.thumb_suffix(CHECKSUM, 64)))

    async def test_cloning_a_database_that_stored_nothing_reports_it(self):
        self.assertFalse(await filestore.clone_database_files("src", "dst"))

    async def test_a_failed_copy_leaves_nothing_behind(self):
        """The caller retries under the same target name, and a half-populated prefix would make
        that retry look like a clone that had everything."""
        for i in range(6):
            await filestore.write_bytes("tmpl", f"{i:064x}", b"x")
        self.bucket.fail_copy_after = 2

        with self.assertRaises(RuntimeError):
            await filestore.clone_database_files("tmpl", "visitor")

        self.assertEqual([k for k in self.bucket.objects if k.startswith("visitor/")], [])


class MigrationWindowTest(TestCase):
    """Serving while a filestore is being copied from local disk to a bucket.

    Copying a real filestore takes time, and files uploaded while it runs land on disk behind the
    copier. Without a fallback the flip serves 404s for every one of them, so the only safe
    cutover would be one with the application stopped. The behaviour pinned here is what makes a
    live flip safe — and `tests/filestore_s3_e2e.py` proves the same thing against a real
    endpoint, where the redirect half can actually be followed.
    """

    async def setUp(self):
        await super().setUp()
        filestore.reset_backend_cache()
        self.addCleanup(filestore.reset_backend_cache)
        self.bucket = FakeBucket()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        remote = filestore._S3Backend(("b", "https://example.invalid", "auto", "k", "s", "virtual"))
        remote._client = self.bucket
        self.remote = remote
        self.fallback_on = True

        patches = [
            mock.patch.object(filestore, "backend", lambda: remote),
            mock.patch.object(filestore, "filestore_root", lambda: self.tmp.name),
            mock.patch.object(
                filestore, "local_fallback",
                lambda: filestore._LocalBackend() if self.fallback_on else None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def _put_on_disk(self, db, checksum, content):
        path = os.path.join(self.tmp.name, *filestore.relative_path(db, checksum).split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(content)

    async def test_a_file_not_yet_copied_still_reads(self):
        await self._put_on_disk("db1", CHECKSUM, b"on disk")
        self.assertEqual(await filestore.read_bytes("db1", CHECKSUM), b"on disk")
        self.assertTrue(await filestore.exists("db1", CHECKSUM))

    async def test_a_file_already_copied_reads_from_the_bucket(self):
        await filestore.write_bytes("db1", CHECKSUM, b"in bucket")
        self.assertEqual(await filestore.read_bytes("db1", CHECKSUM), b"in bucket")

    async def test_a_file_that_never_existed_is_still_absent(self):
        self.assertIsNone(await filestore.read_bytes("db1", CHECKSUM))
        self.assertFalse(await filestore.exists("db1", CHECKSUM))

    async def test_a_file_not_yet_copied_is_not_redirected_at_a_missing_object(self):
        """An object store signs a URL for a key it does not hold, and the visitor follows it to
        a 404 with nothing able to intervene. Answering "no URL" hands it back to the caller,
        which serves it off disk instead."""
        await self._put_on_disk("db1", CHECKSUM, b"on disk")

        self.assertIsNone(await filestore.url_for("db1", CHECKSUM))
        self.assertIsNotNone(
            await filestore.local_path_for_key(filestore.relative_path("db1", CHECKSUM)))

    async def test_uploads_after_the_flip_go_to_the_bucket(self):
        await filestore.write_bytes("db1", CHECKSUM, b"new")
        self.assertIn(filestore.relative_path("db1", CHECKSUM), self.bucket.objects)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp.name, *filestore.relative_path("db1", CHECKSUM).split("/"))))

    async def test_a_delete_mid_copy_takes_the_local_copy_too(self):
        """Otherwise the next sync pass uploads a file the user already deleted."""
        await self._put_on_disk("db1", CHECKSUM, b"on disk")
        await filestore.write_bytes("db1", CHECKSUM, b"on disk")

        await filestore.remove("db1", CHECKSUM)

        self.assertIsNone(await filestore.read_bytes("db1", CHECKSUM))

    async def test_with_the_fallback_off_disk_is_not_consulted(self):
        """Step 4 of the migration. Left on it would hide a genuinely missing object behind a
        local disk the deployment is meant to have stopped depending on."""
        await self._put_on_disk("db1", CHECKSUM, b"on disk")
        self.fallback_on = False

        self.assertIsNone(await filestore.read_bytes("db1", CHECKSUM))
        self.assertFalse(await filestore.exists("db1", CHECKSUM))

class BackendSelectionTest(TestCase):
    """Which backend a configuration resolves to, and what a broken one does."""

    def _config(self, **overrides):
        values = {"FILESTORE_BACKEND": "local", "FILESTORE_PATH": "filestore/"}
        values.update(overrides)
        return mock.patch.object(
            filestore, "get_config", lambda key, default=None: values.get(key, default)
        )

    async def setUp(self):
        await super().setUp()
        # The backend is cached on its configuration; a test that changes one must not be
        # served the previous test's answer.
        self.addCleanup(filestore.reset_backend_cache)
        filestore.reset_backend_cache()

    async def test_the_default_is_local_storage(self):
        with self._config():
            self.assertEqual(filestore.backend().name, "local")
            self.assertFalse(filestore.backend().supports_urls)

    async def test_s3_is_selected_by_configuration_alone(self):
        with self._config(FILESTORE_BACKEND="s3", FILESTORE_S3_BUCKET="files"):
            self.assertEqual(filestore.backend().name, "s3")
            self.assertTrue(filestore.backend().supports_urls)

    async def test_s3_without_a_bucket_fails_loudly_at_startup(self):
        """Silently falling back to local disk would look healthy and store a production
        instance's attachments on an ephemeral container filesystem."""
        with self._config(FILESTORE_BACKEND="s3"):
            with self.assertRaises(ValueError):
                filestore.backend()

    async def test_the_fallback_is_never_active_on_local_storage(self):
        """It answers a question that only exists while migrating away from disk — so on local
        storage it stays off even if a deployment leaves the setting switched on."""
        with self._config(FILESTORE_BACKEND="local", FILESTORE_LOCAL_FALLBACK=True):
            self.assertIsNone(filestore.local_fallback())

    async def test_the_fallback_is_off_unless_a_deployment_asks_for_it(self):
        """Left on it hides a genuinely missing object behind a local disk, so it must not be
        something a deployment gets by accident."""
        with self._config(FILESTORE_BACKEND="s3", FILESTORE_S3_BUCKET="files"):
            self.assertIsNone(filestore.local_fallback())
        with self._config(FILESTORE_BACKEND="s3", FILESTORE_S3_BUCKET="files",
                          FILESTORE_LOCAL_FALLBACK=True):
            self.assertIsNotNone(filestore.local_fallback())

    async def test_presigning_is_pinned_to_sigv4(self):
        """Left to default, botocore signs presigned URLs for a custom endpoint with the legacy
        v2 scheme. MinIO accepts those, so every test stays green — while AWS regions created
        after 2014 and Cloudflare R2 refuse them, and every image 403s in production.

        Found by `tests/filestore_s3_e2e.py` against a real endpoint, which is the only place it
        was visible; pinned here so it cannot come back without Docker in the loop.
        """
        with self._config(FILESTORE_BACKEND="s3", FILESTORE_S3_BUCKET="files"):
            settings = filestore.backend()._client_settings()
        self.assertEqual(settings["signature_version"], "s3v4")

    async def test_the_addressing_style_is_derived_from_the_endpoint(self):
        """Nobody should have to know this exists. S3 has two request shapes and the host header
        is part of what SigV4 signs, so the wrong one is rejected as a bad signature — but the
        endpoint already says which can work, so it is read rather than asked for."""
        cases = {
            None: "auto",                                        # AWS itself
            "https://fra1.digitaloceanspaces.com": "auto",       # wildcard DNS: subdomain works
            "https://acct.r2.cloudflarestorage.com": "auto",
            "http://127.0.0.1:9000": "path",                     # no DNS for a subdomain of an IP
            "http://minio:9000": "path",                         # nor of a bare container name
        }
        for endpoint, expected in cases.items():
            with self._config(FILESTORE_BACKEND="s3", FILESTORE_S3_BUCKET="files",
                              FILESTORE_S3_ENDPOINT=endpoint):
                settings = filestore.backend()._client_settings()
            self.assertEqual(settings["s3"]["addressing_style"], expected, f"for {endpoint!r}")

    async def test_the_addressing_style_can_still_be_overridden(self):
        """For the one shape the endpoint cannot reveal: an internal, dotted hostname with no
        wildcard DNS, which looks exactly like a hosted provider from here."""
        with self._config(FILESTORE_BACKEND="s3", FILESTORE_S3_BUCKET="files",
                          FILESTORE_S3_ENDPOINT="https://s3.internal.corp:9000",
                          FILESTORE_S3_ADDRESSING_STYLE="path"):
            settings = filestore.backend()._client_settings()
        self.assertEqual(settings["s3"]["addressing_style"], "path")

    async def test_the_endpoint_is_configuration_not_a_hardcoded_provider(self):
        """The bar this has to clear: our own hosting is not on AWS."""
        with self._config(
            FILESTORE_BACKEND="s3",
            FILESTORE_S3_BUCKET="files",
            FILESTORE_S3_ENDPOINT="https://fra1.digitaloceanspaces.com",
            FILESTORE_S3_REGION="fra1",
            FILESTORE_S3_ADDRESSING_STYLE="path",
        ):
            backend = filestore.backend()
            self.assertEqual(backend._endpoint, "https://fra1.digitaloceanspaces.com")
            self.assertEqual(backend._region, "fra1")
            self.assertEqual(backend._addressing, "path")


class BackupArchiveSafetyTest(TestCase):
    """The restore endpoint unpacks an archive somebody uploaded."""

    async def test_a_zip_entry_cannot_escape_the_destination(self):
        """`extractall` honours the path inside the entry, so `../../` writes wherever the
        process can. The endpoint is control-panel gated, but a gate is not a reason to hand an
        uploaded archive the filesystem."""
        import io
        import tempfile
        import zipfile

        from fullfinity.engine.api.database import _safe_zip_members

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("database.sql", "-- dump --")
            archive.writestr("filestore/db/ab/cd/abc", b"legitimate")
            archive.writestr("../../../etc/whatever", b"escaped")
            archive.writestr("/absolute/path", b"escaped")

        with tempfile.TemporaryDirectory() as destination:
            with zipfile.ZipFile(buf) as archive:
                kept = [m.filename for m in _safe_zip_members(archive, destination)]

        self.assertIn("database.sql", kept)
        self.assertIn("filestore/db/ab/cd/abc", kept)
        self.assertNotIn("../../../etc/whatever", kept)
        self.assertEqual(len(kept), 2, f"an escaping entry survived: {kept}")
