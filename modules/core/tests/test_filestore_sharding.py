# SPDX-License-Identifier: Apache-2.0
"""Filestore layout and the safety of deleting one.

Two concerns that share a root cause — code deriving an on-disk path from a database name
and a checksum:

* **Layout.** Files are content-addressed and used to be written flat into
  `<FILESTORE_PATH>/<db>/`. One entry per distinct file, forever, in one directory: on ext4
  that ends in ENOSPC from a full `dir_index` htree while df still shows free space, and
  long before that every enumeration of the directory becomes a linear scan. They are now
  fanned out into `ab/cd/` buckets (ledger id 20 migrates existing ones).

* **Deletion.** `delete_database` rmtree's the filestore directory. `FILESTORE_PATH` is
  deployment-configured and can point at a directory holding more than filestores, and a
  database name may be any `[A-Za-z_][A-Za-z0-9_]*` — `Desktop`, `Documents`, `snap`. The
  drop also ran `DROP DATABASE IF EXISTS`, which succeeds for a name that was never a
  database, so the rmtree fired regardless. These pin the guards that close that.
"""

import os
import tempfile
from unittest import mock

from fullfinity.engine.testing import TestCase
from fullfinity.engine import filestore
from fullfinity.engine.api.database import resolve_filestore_dir

CHECKSUM = "abcdef" + "0" * 58
LEGACY = "1" * 64


class FilestoreLayoutTest(TestCase):
    def _root(self, tmp):
        return mock.patch.object(filestore, "filestore_root", lambda: tmp)

    async def test_files_are_written_into_checksum_buckets(self):
        with tempfile.TemporaryDirectory() as tmp, self._root(tmp):
            key = await filestore.write_bytes("db1", CHECKSUM, b"hello")
            self.assertEqual(key, "db1/ab/cd/" + CHECKSUM)
            self.assertEqual(
                os.path.relpath(filestore.existing_path("db1", CHECKSUM), tmp),
                os.path.join("db1", "ab", "cd", CHECKSUM),
            )
            self.assertEqual(await filestore.read_bytes("db1", CHECKSUM), b"hello")

    async def test_relative_path_stored_on_the_row_is_sharded_and_portable(self):
        with tempfile.TemporaryDirectory() as tmp, self._root(tmp):
            rel = filestore.relative_path("db1", CHECKSUM)
        # POSIX-separated whatever the host is: the same string is an object key, where a
        # backslash would be a literal character rather than a separator.
        self.assertEqual(rel, "db1/ab/cd/" + CHECKSUM)
        self.assertFalse(os.path.isabs(rel), "a stored path must not pin the DB to one host")

    async def test_a_flat_file_written_before_the_fan_out_still_resolves(self):
        """Reads must not depend on the migration having run."""
        with tempfile.TemporaryDirectory() as tmp, self._root(tmp):
            os.makedirs(os.path.join(tmp, "db1"))
            flat = os.path.join(tmp, "db1", LEGACY)
            with open(flat, "wb") as handle:
                handle.write(b"old")
            self.assertEqual(filestore.existing_path("db1", LEGACY), flat)
            self.assertEqual(await filestore.read_bytes("db1", LEGACY), b"old")

    async def test_migration_moves_flat_files_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp, self._root(tmp):
            os.makedirs(os.path.join(tmp, "db1"))
            with open(os.path.join(tmp, "db1", LEGACY), "wb") as handle:
                handle.write(b"old")

            self.assertEqual(filestore.migrate_flat_to_sharded("db1"), 1)
            self.assertEqual(
                os.path.relpath(filestore.existing_path("db1", LEGACY), tmp),
                os.path.join("db1", "11", "11", LEGACY),
            )
            # Re-running (or running on an already-sharded store) does nothing.
            self.assertEqual(filestore.migrate_flat_to_sharded("db1"), 0)

    async def test_migration_leaves_operational_directories_alone(self):
        """`thumbs/` and `import_tmp/` are not content-addressed files."""
        with tempfile.TemporaryDirectory() as tmp, self._root(tmp):
            os.makedirs(os.path.join(tmp, "db1", "thumbs"))
            with open(os.path.join(tmp, "db1", "notes.txt"), "wb") as handle:
                handle.write(b"x")

            self.assertEqual(filestore.migrate_flat_to_sharded("db1"), 0)
            self.assertTrue(os.path.isdir(os.path.join(tmp, "db1", "thumbs")))
            self.assertTrue(os.path.isfile(os.path.join(tmp, "db1", "notes.txt")))


class FilestoreDeletionGuardTest(TestCase):
    async def test_a_database_name_resolves_to_a_directory_inside_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("fullfinity.engine.api.database.get_config", lambda key, *a: tmp):
                self.assertEqual(resolve_filestore_dir("mydb"), os.path.join(os.path.realpath(tmp), "mydb"))

    async def test_the_filestore_root_itself_is_never_a_deletion_target(self):
        """A blank or `.`-ish name must not resolve to the root and take everything."""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("fullfinity.engine.api.database.get_config", lambda key, *a: tmp):
                with self.assertRaises(Exception):
                    resolve_filestore_dir("")

    async def test_a_name_cannot_escape_the_filestore_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("fullfinity.engine.api.database.get_config", lambda key, *a: tmp):
                for escape in ("../evil", "a/b", "/etc"):
                    with self.assertRaises(Exception):
                        resolve_filestore_dir(escape)

    async def test_an_ordinary_home_directory_name_is_still_only_resolved_under_the_root(self):
        """`Desktop` is a legal database name; it must never resolve outside the filestore.

        This is the shape of the original hazard: FILESTORE_PATH pointed at a home
        directory, so `<root>/Desktop` WAS the user's Desktop. The path check can't fix a
        FILESTORE_PATH that overlaps real data — that is what the "database must exist"
        check in `delete_database` is for — but it does guarantee the target is always a
        direct child of the configured root and never anything above or beside it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("fullfinity.engine.api.database.get_config", lambda key, *a: tmp):
                resolved = resolve_filestore_dir("Desktop")
            self.assertEqual(os.path.dirname(resolved), os.path.realpath(tmp))
