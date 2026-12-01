# SPDX-License-Identifier: Apache-2.0
"""A database's files must live under the prefix it owns, and leave with it.

Three bugs shipped here, all silent, all the same shape — something addressed the filestore
by the database's NAME while the database's real prefix is a minted id:

1. `create_database` recorded the minted id in `params` only AFTER the install had already
   written every module icon and demo image. Until that row existed `Env.filestore_id()` fell
   back to the name and cached it, so the whole install wrote to a prefix the database does
   not own. `delete_database` removes `<store_id>`, so `<db_name>` was left behind — one
   orphaned directory per database ever created (128 of them had accumulated), `backup`
   omitted every file in it, and a restore under another name could not find them.
2. e-signature keys were written to `<FILESTORE_PATH>/<db_name>/esignature/` directly,
   bypassing the filestore entirely — the same three consequences, for the one file that makes
   past signatures verifiable.
3. `read_store_id` raised on a database with no `params` table — a HALF-CREATED one, which is
   exactly what a killed run leaves. `delete_database` asks it first, so those could never be
   dropped, and the reaper that calls it swallows the exception.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k filestore_lifecycle
"""
import os

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.config import get_config
from fullfinity.engine.testing import TestCase


def _root() -> str:
    return os.path.realpath(get_config("FILESTORE_PATH"))


class TestFilesLiveUnderTheOwnedPrefix(TestCase):
    async def test_the_prefix_is_a_minted_id_not_the_database_name(self):
        """The whole point of the indirection: a name is renameable, an id is not."""
        env = env_ctx.get()
        store_id = await env.filestore_id()
        self.assertNotEqual(
            store_id, env.db_name,
            "this database is addressing its files by name — a rename or a restore under "
            "another name would strand every one of them",
        )

    async def test_nothing_is_written_under_the_database_name(self):
        """The regression itself, asserted against the live test database.

        This database was created by the same `create_database` every database goes through,
        and its install wrote real files. If any of them landed under the name, the directory
        is sitting there now.
        """
        stray = os.path.join(_root(), env_ctx.get().db_name)
        self.assertFalse(
            os.path.isdir(stray),
            f"{stray} exists — something wrote to the database's NAME rather than the "
            f"prefix it owns. Those files are invisible to backup and are left behind when "
            f"the database is dropped.",
        )

    async def test_the_owned_prefix_is_where_the_files_actually_are(self):
        """The other half: not writing to the name is worthless if nothing reaches the id."""
        store_id = await env_ctx.get().filestore_id()
        owned = os.path.join(_root(), store_id)
        self.assertTrue(os.path.isdir(owned), f"{owned} does not exist")
        count = sum(len(files) for _, _, files in os.walk(owned))
        self.assertGreater(
            count, 0,
            "the owned prefix holds no files at all, which means the install's images and "
            "attachments went somewhere else",
        )


class TestImportScratchIsAlsoOwned(TestCase):
    """The import scratch directory was the last thing still keyed by the name.

    Worth its own test rather than leaning on `test_nothing_is_written_under_the_database_name`
    above: that one samples the filesystem at the moment it runs, so a writer that fires later
    in the suite passes it. This asks the function directly.
    """

    async def test_scratch_lives_under_the_owned_prefix(self):
        from fullfinity.engine.api.api import _import_tmp_dir

        env = env_ctx.get()
        store_id = await env.filestore_id()
        scratch = os.path.realpath(_import_tmp_dir())

        self.assertEqual(
            os.path.basename(os.path.dirname(scratch)), store_id,
            f"import scratch is at {scratch}, which is not under this database's own prefix "
            f"({store_id}) — it will be left behind when the database is dropped",
        )
        self.assertNotIn(
            os.sep + env.db_name + os.sep, scratch + os.sep,
            "import scratch is keyed by the database NAME",
        )


class TestAnUnreachableDatabaseIsStillDroppable(TestCase):
    """PostgreSQL marks a database **invalid** when a DROP is interrupted partway, and an
    invalid database refuses every connection — so the only operation left is the drop being
    attempted. `delete_database` reads the filestore prefix first, and letting that connection
    failure raise made such a database undroppable forever, since the reaper swallows
    exceptions. An interrupted drop compounded itself into a permanent orphan.

    Driven by making the connection fail rather than by creating an invalid database: producing
    one means interrupting a real DROP at the right instant, which is racy, and what is under
    test is the handling, not PostgreSQL's behaviour.
    """

    async def _with_unreachable_connection(self, fn, *args):
        import asyncpg

        from fullfinity.engine.api import database as db_api

        async def _refuse(*_args, **_kwargs):
            raise asyncpg.exceptions.ObjectNotInPrerequisiteStateError(
                'cannot connect to invalid database "x"'
            )

        original = db_api._connect_to
        db_api._connect_to = _refuse
        try:
            return await fn(*args)
        finally:
            db_api._connect_to = original

    async def test_the_prefix_falls_back_to_the_name(self):
        from fullfinity.engine.api.database import _store_id_of

        resolved = await self._with_unreachable_connection(_store_id_of, "some_invalid_db")
        self.assertEqual(
            resolved, "some_invalid_db",
            "an unreachable database must resolve to its own name so the drop can proceed",
        )

    async def test_it_is_treated_as_owning_its_files(self):
        """Nothing else can be pointing at a prefix that is a database's own name."""
        from fullfinity.engine.api.database import _owns_its_files

        self.assertTrue(
            await self._with_unreachable_connection(_owns_its_files, "some_invalid_db")
        )


class TestIdentityToleratesAHalfCreatedDatabase(TestCase):
    async def test_reading_the_store_id_survives_a_missing_params_table(self):
        """A database killed mid-create has no `params`, and must still be droppable.

        Exercised against a connection whose `params` is not visible rather than by creating a
        broken database: the behaviour under test is entirely in how the missing table is
        handled, and a real half-created database is expensive to make and racy to clean up.
        """
        from fullfinity.engine.filestore_identity import owns_its_files, read_store_id

        class _NoParams:
            """A connection whose every params query fails the way Postgres fails it."""

            async def fetchrow(self, *args, **kwargs):
                raise self._undefined()

            async def fetchval(self, *args, **kwargs):
                raise self._undefined()

            @staticmethod
            def _undefined():
                import asyncpg

                return asyncpg.exceptions.UndefinedTableError('relation "params" does not exist')

        conn = _NoParams()
        # Falls back to the name — which is where such a database's files would be, and is the
        # answer `delete_database` needs in order to remove them.
        self.assertEqual(await read_store_id(conn, "some_half_made_db"), "some_half_made_db")
        # And it owns them: nothing else can be using a prefix that is its own name.
        self.assertTrue(await owns_its_files(conn))


class TestAFailedCreateLeavesNothingBehind(TestCase):
    """A database whose initialisation fails must take its minted prefix with it.

    The record of which prefix a database owns is a `params` row written INSIDE the install
    transaction, so a failure — or a SIGTERM, which the test command turns into
    KeyboardInterrupt — rolls it back. Whoever drops the database later asks it for its
    prefix, is told its name, and the `<name>_fs<hex>` it really wrote into is never named
    again. That left one empty directory per interrupted test run in the filestore root (27
    from a single afternoon). Only the creating process knows the id, so it must clean up.
    """

    async def _create_failing(self, exc_type):
        import uuid

        from fullfinity.engine.api import database as db_api
        from fullfinity.engine.db import DatabaseManager

        name = f"dev_scratch_fsfail_{uuid.uuid4().hex[:8]}"
        seen = {}

        async def _fail(db_manager, db_name, store_id, *rest):
            # What a real install does before it can fail: write into the minted prefix.
            seen["store_id"] = store_id
            os.makedirs(os.path.join(_root(), store_id), exist_ok=True)
            with open(os.path.join(_root(), store_id, "icon.png"), "wb") as handle:
                handle.write(b"x")
            raise exc_type("install died")

        original = db_api._initialise_database
        db_api._initialise_database = _fail
        try:
            with self.assertRaises(exc_type):
                await db_api.create_database(name)
        finally:
            db_api._initialise_database = original
            # Belt and braces so a failing assertion never strands the database it is about.
            try:
                await DatabaseManager().drop_database(name)
            except Exception:
                pass
        return name, seen["store_id"]

    async def _assert_gone(self, name, store_id):
        import asyncpg

        conn = await asyncpg.connect(
            user=get_config("DB_USERNAME"), password=get_config("DB_PASSWORD"),
            host=get_config("DB_HOST"), port=get_config("DB_PORT"), database="postgres",
        )
        try:
            exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        finally:
            await conn.close()
        self.assertIsNone(exists, f"database {name} survived its failed creation")
        self.assertFalse(
            os.path.isdir(os.path.join(_root(), store_id)),
            f"{store_id} survived its database's failed creation — nothing can ever name it again",
        )

    async def test_an_error_during_install_removes_database_and_prefix(self):
        await self._assert_gone(*await self._create_failing(RuntimeError))

    async def test_an_interrupt_during_install_removes_database_and_prefix(self):
        """SIGTERM/SIGHUP arrive as KeyboardInterrupt in the test command — not an Exception."""
        await self._assert_gone(*await self._create_failing(KeyboardInterrupt))


class TestTheReaperSweepsOrphanedTestPrefixes(TestCase):
    """The SIGKILL backstop: a run killed mid-create leaves a prefix no database can name.

    Driven with a private run prefix so it can never touch a real run's files.
    """

    PREFIX = "zzfs"  # as long as "test", so the labels are cut where a real run's are

    async def setUp(self):
        await super().setUp()
        from fullfinity.engine import filestore

        if filestore.backend().name != "local":
            self.skipTest("asserts against directories on local disk")

    def _make(self, db_name):
        """A prefix minted exactly as `create_database` mints one for `db_name`."""
        from fullfinity.engine.filestore_identity import new_store_id

        path = os.path.join(_root(), new_store_id(db_name))
        os.makedirs(path)
        with open(os.path.join(path, "f"), "wb") as handle:
            handle.write(b"x")
        return path

    async def test_only_an_old_unclaimed_stamped_prefix_is_removed(self):
        import shutil
        from datetime import datetime, timezone

        from fullfinity.engine.api.database import _reap_orphaned_test_filestores
        from fullfinity.engine.db import DatabaseManager

        now = datetime.now(timezone.utc)
        young_stamp = now.strftime("%Y%m%d_%H%M%S")
        claimed_db = f"{self.PREFIX}_20200101_000001_abcdef12"

        orphan = self._make(f"{self.PREFIX}_20200101_000000_abcdef12")
        claimed = self._make(claimed_db)
        young = self._make(f"{self.PREFIX}_{young_stamp}_abcdef12")
        unstamped = self._make(f"{self.PREFIX}_somethingelse")
        await DatabaseManager().create_database(claimed_db)
        try:
            swept = await _reap_orphaned_test_filestores(self.PREFIX, 3600, now)
            self.assertEqual(swept, 1)
            self.assertFalse(os.path.isdir(orphan), "an orphaned run's prefix was left behind")
            self.assertTrue(os.path.isdir(claimed), "a prefix whose database still exists was removed")
            self.assertTrue(os.path.isdir(young), "a prefix younger than the threshold was removed")
            self.assertTrue(os.path.isdir(unstamped), "a prefix without the run stamp was removed")
        finally:
            await DatabaseManager().drop_database(claimed_db)
            for path in (orphan, claimed, young, unstamped):
                shutil.rmtree(path, ignore_errors=True)


class TestNamedImportScratchIsNotLeftBehind(TestCase):
    """`<FILESTORE_PATH>/<db_name>/import_tmp` was created for every database the stale-import
    reaper visited before the filestore id was cached — and `delete_database` removes only the
    owned prefix, so one empty directory per database ever dropped piled up beside the filestore."""

    async def test_the_reaper_does_not_create_the_scratch_it_looks_in(self):
        import tempfile
        from unittest import mock

        from fullfinity.engine.api import api
        from fullfinity.engine.env import Env

        env = env_ctx.get()
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(api, "get_config", lambda k, d=None: root if k == "FILESTORE_PATH" else d), \
                mock.patch.dict(Env._filestore_ids, clear=False):
            Env._filestore_ids.pop(env.db_name, None)        # the cold cache that used the name
            self.assertEqual(api._reap_stale_import_sessions(), 0)
            self.assertEqual(os.listdir(root), [], "the reaper created a scratch directory")

    async def test_deleting_a_database_removes_scratch_kept_under_its_name_and_nothing_else(self):
        import tempfile
        from unittest import mock

        from fullfinity.engine.api import database

        with tempfile.TemporaryDirectory() as root, \
                mock.patch("fullfinity.engine.filestore.filestore_root", lambda: root):
            os.makedirs(os.path.join(root, "gone_db", "import_tmp"))
            open(os.path.join(root, "gone_db", "import_tmp", "s.jsonl"), "w").close()
            database._discard_named_scratch("gone_db")
            self.assertFalse(os.path.exists(os.path.join(root, "gone_db")))

            # A name directory holding anything else is someone's directory: only our scratch goes.
            os.makedirs(os.path.join(root, "Documents", "import_tmp"))
            open(os.path.join(root, "Documents", "taxes.pdf"), "w").close()
            database._discard_named_scratch("Documents")
            self.assertEqual(os.listdir(os.path.join(root, "Documents")), ["taxes.pdf"])
