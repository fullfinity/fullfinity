# SPDX-License-Identifier: Apache-2.0
"""Which prefix a database's files live under, and why it is not the database's name.

A filestore key begins with one segment naming the database that owns it. While that segment
WAS the name, three things were broken and none of them announced itself:

* restoring an archive under a different name wrote every byte under the ORIGINAL name, so the
  restore reported success and served 404s for every attachment in it;
* a database could not be renamed at all, the name being embedded in every key already written;
* two databases called the same thing on different nodes sharing one bucket were ONE prefix —
  each serving the other's files, which is a tenant boundary, not an inconvenience.

So the prefix is minted, stored inside the database, and never derived from the name. What is
pinned here is that identity: how it is produced, that it survives a dump, that it falls back
correctly for a database that predates it, and that the ledger's pass writes it down without
moving anything.
"""

from fullfinity.engine import filestore
from fullfinity.engine.base import get_model
from fullfinity.engine.db import validate_identifier
from fullfinity.engine.filestore_identity import (
    OWNER_PARAM,
    PARAM_NAME,
    live_owner,
    new_store_id,
    owns_its_files,
    read_store_id,
    write_owner,
    write_store_id,
)
from fullfinity.engine.env import Env
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import pin_filestore_id


class StoreIdTest(TestCase):
    async def setUp(self):
        await super().setUp()
        # The id is memoised per worker for the life of a database, so a test that changes it
        # must not be answered from what a previous one left behind.
        Env._filestore_ids.pop(self.env.db_name, None)
        self.addCleanup(Env._filestore_ids.pop, self.env.db_name, None)

    async def _clear_stored_id(self):
        await self.env.conn.execute("DELETE FROM params WHERE name = $1", PARAM_NAME)
        Env._filestore_ids.pop(self.env.db_name, None)

    # -- minting -----------------------------------------------------------------------

    def test_a_minted_id_is_a_usable_identifier(self):
        """It is a directory name on local disk, and `validate_identifier` refuses a leading
        digit — which a bare uuid4 hex has about six times in ten. That would have been a clone
        that worked against a bucket and threw on disk."""
        for _ in range(50):
            validate_identifier(new_store_id("acme_holdings"))

    def test_two_mints_never_collide(self):
        self.assertEqual(len({new_store_id("acme_holdings") for _ in range(1000)}), 1000)

    def test_two_databases_of_the_SAME_NAME_still_mint_different_ids(self):
        """The whole reason the prefix stopped being the name. Two nodes each holding a
        `production` against one bucket must be two prefixes, not one — so the label may repeat
        as much as it likes, and the minted half is what keeps them apart."""
        self.assertEqual(len({new_store_id("production") for _ in range(1000)}), 1000)

    def test_a_minted_id_is_labelled_with_the_database_it_was_minted_for(self):
        """The label is the whole point of carrying one: a filestore root is a flat list of
        prefixes, and an operator has to be able to read which is which off the screen rather
        than reconstructing it by connecting to every database in turn."""
        self.assertTrue(new_store_id("acme_holdings").startswith("acme_holdings_fs"))

    def test_a_name_too_long_to_carry_is_truncated_to_a_usable_identifier(self):
        """63 characters is `validate_identifier`'s ceiling, and it is Postgres's, so a name can
        reach it with nothing left over. The label gives way; the minted half never does."""
        minted = new_store_id("d" * 63)

        self.assertTrue(len(minted) <= 63)
        validate_identifier(minted)
        self.assertTrue(minted.startswith("d" * 28 + "_fs"))

    def test_a_name_that_cannot_be_a_label_is_refused_rather_than_dropped(self):
        """There is ONE shape, and it leads with the database's name. A prefix that does not is
        unreadable in the only place these are ever seen — a flat directory listing — so a name
        that cannot lead one is an error, not an id with the label quietly left off. Nothing
        real reaches this: the regex is `validate_identifier`'s own, and every database name has
        already been through it."""
        for unusable in ("9lives", "has spaces", "dash-ed", "", None):
            with self.assertRaises(ValueError):
                new_store_id(unusable)

    def test_there_is_no_way_to_mint_a_prefix_that_is_not_led_by_a_database_name(self):
        """The property the directory listing depends on, asserted directly: whatever a database
        is called, its prefix starts with that name. Minting one without a name is not a second
        shape that is merely discouraged — it does not typecheck."""
        for name in ("acme_holdings", "production", "d" * 63, "x"):
            self.assertTrue(new_store_id(name).startswith(name[:28] + "_fs"))

        with self.assertRaises(TypeError):
            new_store_id()

    # -- storage -----------------------------------------------------------------------

    async def test_the_id_round_trips_through_the_database(self):
        """Stored INSIDE the database on purpose: that is what makes it travel with a dump."""
        minted = new_store_id(self.env.db_name)
        await write_store_id(self.env.conn, minted)

        self.assertEqual(await read_store_id(self.env.conn, self.env.db_name), minted)

    async def test_writing_twice_replaces_rather_than_duplicates(self):
        """A restore writes one into a database whose dump already carried another."""
        first, second = new_store_id(self.env.db_name), new_store_id(self.env.db_name)
        await write_store_id(self.env.conn, first)
        await write_store_id(self.env.conn, second)

        self.assertEqual(await read_store_id(self.env.conn, self.env.db_name), second)
        rows = await self.env.conn.fetch("SELECT id FROM params WHERE name = $1", PARAM_NAME)
        self.assertEqual(len(rows), 1)

    async def test_a_database_from_before_ids_falls_back_to_its_name(self):
        """Which is exactly where its files are. That fallback is what let this ship without
        moving a single object."""
        await self._clear_stored_id()

        self.assertEqual(
            await read_store_id(self.env.conn, self.env.db_name), self.env.db_name
        )
        self.assertEqual(await self.env.filestore_id(), self.env.db_name)

    async def test_the_environment_serves_the_stored_id(self):
        minted = new_store_id(self.env.db_name)
        await write_store_id(self.env.conn, minted)
        Env._filestore_ids.pop(self.env.db_name, None)

        self.assertEqual(await self.env.filestore_id(), minted)

    async def test_the_id_is_not_the_database_name(self):
        """The whole point, stated as an assertion: a name is reusable on another node and
        changeable by a restore, so nothing may derive the prefix from it."""
        minted = new_store_id(self.env.db_name)
        await write_store_id(self.env.conn, minted)
        Env._filestore_ids.pop(self.env.db_name, None)

        self.assertNotEqual(await self.env.filestore_id(), self.env.db_name)

    # -- the ledger's pass ---------------------------------------------------------------

    async def test_the_migration_pins_an_existing_database_to_its_current_name(self):
        """It records where the files ALREADY are rather than moving them, so the pass costs
        nothing and cannot fail part-way through a filestore."""
        await self._clear_stored_id()

        await pin_filestore_id(self.env)

        self.assertEqual(
            await read_store_id(self.env.conn, self.env.db_name), self.env.db_name
        )

    async def test_the_migration_leaves_a_database_that_already_has_one_alone(self):
        """A database created at or after the id — or restored from an archive — carries its
        own, and re-pointing it at its name would strand every file it holds."""
        minted = new_store_id(self.env.db_name)
        await write_store_id(self.env.conn, minted)

        await pin_filestore_id(self.env)

        self.assertEqual(await read_store_id(self.env.conn, self.env.db_name), minted)

    async def test_the_migration_runs_twice_without_complaint(self):
        await self._clear_stored_id()

        await pin_filestore_id(self.env)
        await pin_filestore_id(self.env)

        rows = await self.env.conn.fetch("SELECT id FROM params WHERE name = $1", PARAM_NAME)
        self.assertEqual(len(rows), 1)

    # -- what the id is FOR ---------------------------------------------------------------

    async def test_an_attachment_is_written_under_the_id_not_the_name(self):
        """The end-to-end shape: upload a file and the key it lands on carries the prefix, so
        the row addresses the same bytes whatever the database is later called."""
        minted = new_store_id(self.env.db_name)
        # Removed by hand, because nothing else can. This is the one test that writes REAL
        # bytes to a prefix of its own invention, and bytes on disk are outside the
        # transaction: the rollback at the end of the run erases the `params` row naming
        # `minted`, so `delete_database` then asks the database for its prefix and is told the
        # one it was created with. The directory this test made is never named by anyone
        # again — one leaked filestore per test run, growing forever.
        self.addCleanup(filestore.delete_database_files, minted)
        await write_store_id(self.env.conn, minted)
        Env._filestore_ids.pop(self.env.db_name, None)

        from fullfinity.modules.core.tests.test_attachment import PNG_BYTES_ALT
        import base64

        Attachment = get_model("Attachment")
        attachment_id = await Attachment.create_from_file(
            file_content=base64.b64encode(PNG_BYTES_ALT).decode(),
            filename="pixel.png",
            is_public=True,
        )
        attachment = await Attachment.filter(id=attachment_id).first()

        self.assertTrue(
            attachment.filepath.startswith(f"{minted}/"),
            f"stored under {attachment.filepath!r}, not the database's filestore id",
        )


class OwnershipTest(TestCase):
    """Being handed an id is not the same as being the database it was minted for.

    The id travels inside the database, which is what makes a `pg_restore` onto new hardware
    keep its files — and is also what makes a Postgres-level COPY carry the original's prefix.
    `pg_dump prod | psql staging` or a hand-run `CREATE DATABASE staging TEMPLATE prod` produces
    two live databases pointed at one prefix: the copy writes into the original's files, and
    dropping the copy would delete every one of them.

    Nothing inside a database can tell that apart from a disaster restore, so it is not guessed.
    What is pinned here is that the copy is RECOGNISED, and that recognition blocks exactly one
    thing — deletion — while leaving reads and writes alone.
    """

    async def _stamp_a_different_database(self):
        """Make this database look like what it would look like after being copied here by
        Postgres: carrying a stamp that was minted somewhere else."""
        await write_owner(self.env.conn, "someothercluster:999999")

    async def test_a_freshly_stamped_database_owns_its_files(self):
        await write_owner(self.env.conn)
        self.assertTrue(await owns_its_files(self.env.conn))

    async def test_a_database_copied_by_postgres_does_not(self):
        """The stamp names the Postgres database it was minted against, and every way of
        copying a database with Postgres lands on a new oid."""
        await self._stamp_a_different_database()
        self.assertFalse(await owns_its_files(self.env.conn))

    async def test_an_unstamped_database_owns_its_files(self):
        """Not a gap: a database with no stamp has no minted id either, so its prefix is its
        own name and nothing else can be using it."""
        await self.env.conn.execute("DELETE FROM params WHERE name = $1", OWNER_PARAM)
        self.assertTrue(await owns_its_files(self.env.conn))

    async def test_the_stamp_is_this_databases_own_identity(self):
        stamped = await write_owner(self.env.conn)
        self.assertEqual(stamped, await live_owner(self.env.conn))
        stored = await self.env.conn.fetchval(
            "SELECT value FROM params WHERE name = $1", OWNER_PARAM
        )
        self.assertEqual(stored, stamped)

    async def test_the_environment_reports_it(self):
        await self._stamp_a_different_database()
        self.assertFalse(await self.env.filestore_owns_its_files())
        await write_owner(self.env.conn)
        self.assertTrue(await self.env.filestore_owns_its_files())

    async def test_reclaim_will_not_delete_files_it_does_not_own(self):
        """The case this exists for: a staging copy sweeping its orphans would take the bytes
        production is still serving."""
        from unittest import mock

        from fullfinity.engine import filestore as filestore_module

        await self._stamp_a_different_database()
        Reclaim = get_model("FilestoreReclaim")
        await Reclaim.create(checksum="c" * 64)

        with mock.patch.object(filestore_module, "remove_many") as removal:
            await Reclaim.reclaim()

        removal.assert_not_called()

    async def test_reclaim_deletes_normally_when_the_database_owns_its_files(self):
        """The other half, so the guard above cannot pass by never deleting anything."""
        from unittest import mock

        from fullfinity.engine import filestore as filestore_module

        await write_owner(self.env.conn)
        Reclaim = get_model("FilestoreReclaim")
        await Reclaim.create(checksum="c" * 64)

        async def _noop(*args, **kwargs):
            return None

        with mock.patch.object(filestore_module, "remove_many", side_effect=_noop) as removal:
            await Reclaim.reclaim()

        removal.assert_called_once()
