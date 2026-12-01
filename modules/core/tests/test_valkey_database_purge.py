# SPDX-License-Identifier: Apache-2.0
"""Dropping a database must take its Valkey keys with it.

Two of the six Valkey databases are keyed by database NAME and hold entries that never
expire: the valstore slice a module writes into (db15) and the cross-worker cache-version
counters (db13). Nothing swept them when a database was deleted, so every database that had
ever existed left its keys behind — and the `test` command creates and drops one per run,
which is how a development box accumulated hundreds of keys belonging to databases that
were gone weeks earlier.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k DatabaseKeyPurge
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.valkey import ValStore, get_valkey, purge_database_keys

# Names that cannot collide with a real database on the machine running this.
DOOMED = "dev_scratch_purge_probe"
BYSTANDER = "dev_scratch_purge_bystander"
# Ends with the doomed name's last segment, to prove the sweep anchors on the separator
# rather than matching any name that happens to end the same way.
LOOKALIKE = "dev_scratch_purge_probe_two"


class DatabaseKeyPurgeTest(TestCase):
    async def setUp(self):
        self.valstore = get_valkey("valstore_valkey")
        self.versions = get_valkey("versioned_cache_valkey")
        self.keys = {}
        for db in (DOOMED, BYSTANDER, LOOKALIKE):
            self.keys[db] = (f"{ValStore._PREFIX}:{db}:crm:counter", f"menu_cache:{db}")
            self.valstore.set(self.keys[db][0], "1")
            self.versions.set(self.keys[db][1], "5")
        self.addCleanup(self._drop_everything)

    def _drop_everything(self):
        for valstore_key, version_key in self.keys.values():
            self.valstore.delete(valstore_key)
            self.versions.delete(version_key)

    async def test_a_dropped_database_leaves_no_keys_behind(self):
        removed = purge_database_keys(DOOMED)

        self.assertEqual(removed, 2, "both the valstore entry and the version counter")
        self.assertIsNone(self.valstore.get(self.keys[DOOMED][0]))
        self.assertIsNone(self.versions.get(self.keys[DOOMED][1]))

    async def test_another_database_is_untouched(self):
        purge_database_keys(DOOMED)

        self.assertIsNotNone(self.valstore.get(self.keys[BYSTANDER][0]))
        self.assertIsNotNone(self.versions.get(self.keys[BYSTANDER][1]))

    async def test_a_similarly_named_database_is_untouched(self):
        """The sweep matches whole names, not suffixes — deleting one tenant must not
        silently reset another whose name merely extends it."""
        purge_database_keys(DOOMED)

        self.assertIsNotNone(self.valstore.get(self.keys[LOOKALIKE][0]))
        self.assertIsNotNone(self.versions.get(self.keys[LOOKALIKE][1]))

    async def test_no_name_is_a_no_op(self):
        self.assertEqual(purge_database_keys(""), 0)
        self.assertEqual(purge_database_keys(None), 0)
        self.assertIsNotNone(self.valstore.get(self.keys[DOOMED][0]),
                             "an empty name must never be read as 'everything'")
