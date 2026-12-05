# SPDX-License-Identifier: Apache-2.0
"""The database manager's backup archive (engine/backup_archive): what Backup writes, what Restore
reads, and what it refuses.

One format, written by two producers — this server's Backup and a Fullfinity Deploy server's
Download — and read by two readers — this Restore and a Deploy server's Upload. The Deploy side's
agreement with this one is pinned in custom/deploy/tests/test_portable_backups.py; here, the
engine's own side, with PostgreSQL's tools stood in for (a test runner need not carry the
server's version of pg_dump; the Deploy boot test runs the real ones):

* an archive restores into a NEW database, its files under a prefix of its own;
* a custom-format dump is the one written, and a version 1 archive (plain SQL) still restores;
* a file that is not one — not a zip, several databases, a newer version, no dump — is refused in
  words, before anything is created, and an existing database is never restored over;
* a restore that fails part-way leaves no database behind;
* an upload is written to disk a chunk at a time, never read into memory whole.

Run: ./fullfinity-server -c config.yaml test --module core -k backup_archive
"""
import io
import json
import os
import shutil
import tempfile
import uuid
import zipfile

import asyncpg

from fullfinity.engine import backup_archive, filestore
from fullfinity.engine.api import database as db_api
from fullfinity.engine.config import get_config
from fullfinity.engine.db import DatabaseManager
from fullfinity.engine.environment import COPY_MARK, LIVE_PARAM
from fullfinity.engine.filestore_identity import PARAM_NAME
from fullfinity.engine.testing import TestCase

SHA = "ab" * 32


async def _connect(name):
    return await asyncpg.connect(user=get_config("DB_USERNAME"), password=get_config("DB_PASSWORD"),
                                 host=get_config("DB_HOST"), port=get_config("DB_PORT"),
                                 database=name)


def write_archive(path, database="shop", store="shop_fsold", files=None, dump=b"PGDMP-shop",
                  manifest=None, dump_name=backup_archive.DUMP_NAME):
    """An archive as Backup writes one."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(backup_archive.MANIFEST_NAME, json.dumps(
            manifest if manifest is not None
            else backup_archive.manifest_for(database, store, len(files or {}))))
        if dump is not None:
            archive.writestr(dump_name, dump)
        for rest, data in (files or {}).items():
            archive.writestr(f"{backup_archive.FILES_PREFIX}/{store}/{rest}", data)
    return path


class PgStandIn:
    """pg_dump and pg_restore, for a test: a "restore" makes the tables a database has."""

    def __init__(self, fail=False):
        self.loaded = []   # (database, dump bytes, format)
        self.fail = fail

    async def restore(self, name, path, dump_format=None):
        with open(path, "rb") as handle:
            self.loaded.append((name, handle.read(), dump_format))
        if self.fail:
            raise backup_archive.ArchiveError("The database in this backup could not be loaded.")
        # A connection of its own, to the scratch database being restored — never the suite's
        # shared test connection, whose cached plans raw DDL would leave stale.
        scratch = await _connect(name)
        try:
            await scratch.execute("CREATE TABLE params (id serial PRIMARY KEY, name varchar, "
                                  "value varchar, created_date timestamp, updated_date timestamp)")
            await scratch.execute("INSERT INTO params (name, value, created_date, updated_date) "
                                  "VALUES ($1, 'shop_fsold', now(), now())", PARAM_NAME)
        finally:
            await scratch.close()

    async def dump(self, name, path):
        with open(path, "wb") as handle:
            handle.write(b"PGDMP-" + name.encode())


class BackupArchiveCase(TestCase):
    async def setUp(self):
        await super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pg = PgStandIn()
        # The database itself is created for real; what goes into it is the stand-in's. A
        # restore brings its own schema (`create_database(..., generate_schema=False)`), so the
        # install step is skipped here as well.
        originals = (db_api.restore_database, db_api.backup_database, db_api.create_database)

        async def create_empty(name, *args, **kw):
            await DatabaseManager().create_database(name)

        db_api.restore_database = lambda name, path, fmt=None: self.pg.restore(name, path, fmt)
        db_api.backup_database = self.pg.dump
        db_api.create_database = create_empty

        def put_back():
            db_api.restore_database, db_api.backup_database, db_api.create_database = originals
        self.addCleanup(put_back)

    def name(self):
        db = f"dev_scratch_restore_{uuid.uuid4().hex[:8]}"
        self.addCleanup(self._drop, db)
        return db

    async def _drop(self, db):
        if await db_api._database_exists(db):
            await db_api.delete_database(db)

    async def params(self, db):
        conn = await _connect(db)
        try:
            return {r["name"]: r["value"] for r in await conn.fetch("SELECT name, value FROM params")}
        finally:
            await conn.close()


class TestRestore(BackupArchiveCase):
    async def test_an_archive_restores_as_a_new_database_owning_its_files(self):
        db = self.name()
        path = write_archive(f"{self.tmp}/shop.zip", files={
            f"ab/ab/{SHA}": b"the logo", f"thumbs/{SHA}-128.webp": b"small"})
        message = await db_api.restore_archive(db, path)
        self.assertIn("2 file(s) restored", message)
        (_name, dump, fmt), = self.pg.loaded
        self.assertEqual((dump, fmt), (b"PGDMP-shop", backup_archive.CUSTOM))
        params = await self.params(db)
        store = params[PARAM_NAME]
        self.assertNotEqual(store, "shop_fsold", "a prefix of its own, never the archive's")
        self.assertTrue(store.startswith(f"{db}_fs"))
        self.assertEqual(params[LIVE_PARAM], COPY_MARK, "a copy until someone says otherwise")
        self.assertEqual(await filestore.read_key(f"{store}/ab/ab/{SHA}"), b"the logo")
        self.assertEqual(await filestore.read_key(f"{store}/thumbs/{SHA}-128.webp"), b"small")

    async def test_what_backup_writes_restore_reads_back(self):
        source = self.name()
        await db_api.restore_archive(source, write_archive(
            f"{self.tmp}/shop.zip", files={f"ab/ab/{SHA}": b"the logo"}))
        store = (await self.params(source))[PARAM_NAME]
        written = await db_api.write_backup_archive(source, self.tmp)
        self.assertEqual(os.path.basename(written), f"{source}.zip")
        with zipfile.ZipFile(written) as archive:
            contents = backup_archive.inspect(archive)
            manifest = contents.manifest
            self.assertEqual((manifest["version"], manifest["database"], manifest["dump"]),
                             (2, source, {"name": "database.dump", "format": "custom"}))
            self.assertEqual(manifest["filestore"]["store_id"], store)
            self.assertEqual(contents.file_names, [f"filestore/{store}/ab/ab/{SHA}"])
            self.assertEqual(archive.getinfo("database.dump").compress_type, zipfile.ZIP_STORED,
                             "pg_dump compressed it already")
        again = self.name()
        await db_api.restore_archive(again, written)
        moved = (await self.params(again))[PARAM_NAME]
        self.assertEqual(await filestore.read_key(f"{moved}/ab/ab/{SHA}"), b"the logo")

    async def test_a_version_one_archive_of_plain_sql_still_restores(self):
        db = self.name()
        path = write_archive(f"{self.tmp}/old.zip", dump=b"-- PostgreSQL database dump",
                             dump_name=backup_archive.LEGACY_SQL_NAME,
                             manifest={"version": 1, "database": "shop"})
        await db_api.restore_archive(db, path)
        self.assertEqual(self.pg.loaded[0][2], backup_archive.PLAIN)

    async def test_a_wrong_file_is_refused_in_words_and_creates_nothing(self):
        junk = f"{self.tmp}/junk.zip"
        with open(junk, "wb") as handle:
            handle.write(b"not a zip")
        bundle = f"{self.tmp}/bundle.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("manifest.json", json.dumps(backup_archive.bundle_manifest(["a", "b"])))
            archive.writestr("a.zip", b"")
            archive.writestr("b.zip", b"")
        cases = [
            (junk, "not a .zip archive"),
            (bundle, "several databases (a, b)"),
            (write_archive(f"{self.tmp}/new.zip", manifest={"version": 99}), "newer version"),
            (write_archive(f"{self.tmp}/none.zip", dump=None), "holds no database"),
            (write_archive(f"{self.tmp}/bad.zip", dump=b"not a dump"), "damaged"),
        ]
        for path, words in cases:
            db = self.name()
            with self.assertRaises(backup_archive.ArchiveError) as caught:
                await db_api.restore_archive(db, path)
            self.assertIn(words, str(caught.exception))
            self.assertFalse(await db_api._database_exists(db), f"{path} created a database")
        self.assertEqual(self.pg.loaded, [])

    async def test_an_existing_database_is_never_restored_over(self):
        db = self.name()
        await DatabaseManager().create_database(db)
        from fullfinity.engine.exceptions import UserError

        with self.assertRaises(UserError) as caught:
            await db_api.restore_archive(db, write_archive(f"{self.tmp}/shop.zip"))
        self.assertIn("already exists", str(caught.exception))
        self.assertEqual(self.pg.loaded, [], "nothing was loaded into it")
        self.assertTrue(await db_api._database_exists(db), "and it is still there")

    async def test_a_restore_that_fails_leaves_no_database(self):
        db = self.name()
        self.pg.fail = True
        with self.assertRaises(backup_archive.ArchiveError):
            await db_api.restore_archive(db, write_archive(f"{self.tmp}/shop.zip"))
        self.assertFalse(await db_api._database_exists(db), "the name is free for a retry")

    async def test_an_upload_is_written_to_disk_a_chunk_at_a_time(self):
        """It was `await backup_file.read()`: the whole archive in memory, however large."""
        reads = []

        class Upload:
            def __init__(self, data):
                self.stream = io.BytesIO(data)

            async def read(self, size=-1):
                reads.append(size)
                return self.stream.read(size)

        path = write_archive(f"{self.tmp}/shop.zip", files={f"ab/ab/{SHA}": os.urandom(
            3 * db_api._UPLOAD_CHUNK)})
        with open(path, "rb") as handle:
            data = handle.read()
        db = self.name()
        response = await db_api.restore_existing_database(db, Upload(data))
        self.assertEqual(response.status_code, 200, response.body)
        self.assertTrue(reads and all(0 < size <= db_api._UPLOAD_CHUNK for size in reads), reads)

        wrong = await db_api.restore_existing_database(self.name(), Upload(b"not a zip"))
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(json.loads(wrong.body)["message"],
                         "This file is not a Fullfinity backup: it is not a .zip archive.")
