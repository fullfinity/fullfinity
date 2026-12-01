# SPDX-License-Identifier: Apache-2.0
"""JSON fields store native JSONB (not double-encoded strings), and the unwrap migration.

Regression lock for the double-encoding bug: `JSON.to_db_value` used to `json.dumps` the
value and the driver's jsonb codec dumped it *again*, so `{}` landed as the jsonb string
`"{}"` (`jsonb_typeof = 'string'`) rather than a native object — silently breaking every
jsonb operation. This asserts values now land natively, round-trip for every JSON shape,
and that `unwrap_double_encoded_json` repairs a legacy double-encoded row (it is the
`fixture` for that `data` ledger entry).

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k JsonDoubleEncode
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.modules.core.migrations import unwrap_double_encoded_json


class TestJsonDoubleEncode(TestCase):
    async def _typeof(self, table, col, rec_id):
        row = await self.env.conn.fetchrow(
            f"SELECT jsonb_typeof({table}.{col}) AS ty FROM {table} WHERE id = $1", rec_id
        )
        return row["ty"]

    async def test_jde_native_storage_and_roundtrip(self):
        # UserFilter.arch is a plain (non-company-scoped) JSON field.
        UserFilter = get_model("UserFilter")
        tbl = UserFilter._table_name

        cases = {
            "obj": {"a": 1, "nested": {"b": [2, 3]}},
            "arr": [1, "two", {"three": 3}],
            "str": "hello",
            "num": 42,
        }
        recs = {}
        for label, val in cases.items():
            recs[label] = await UserFilter.create(name=f"de_{label}", arch=val)

        # Stored natively: an object is 'object', an array is 'array' — never 'string'
        # for a container (that was the double-encode signature).
        self.assertEqual(await self._typeof(tbl, "arch", recs["obj"].id), "object")
        self.assertEqual(await self._typeof(tbl, "arch", recs["arr"].id), "array")
        self.assertEqual(await self._typeof(tbl, "arch", recs["num"].id), "number")

        # Round-trips to the exact Python value on re-fetch.
        for label, val in cases.items():
            fresh = await UserFilter.filter(id=recs[label].id).first()
            self.assertEqual(fresh.arch, val, f"round-trip failed for {label}")

    async def test_jde_native_jsonb_key_query_works(self):
        # The payoff: with native storage, jsonb key operators actually work.
        UserFilter = get_model("UserFilter")
        tbl = UserFilter._table_name
        rec = await UserFilter.create(name="de_key", arch={"kind": "special"})
        row = await self.env.conn.fetchrow(
            f"SELECT 1 AS ok FROM {tbl} WHERE {tbl}.arch->>'kind' = 'special' AND id = $1",
            rec.id,
        )
        self.assertIsNotNone(row, "jsonb ->> key lookup should match a natively-stored object")

    async def test_jde_unwrap_migration_repairs_legacy_row(self):
        # Simulate a legacy double-encoded row: a jsonb *string* whose text is `{"a": 1}`.
        UserFilter = get_model("UserFilter")
        tbl = UserFilter._table_name
        rec = await UserFilter.create(name="de_legacy", arch={"placeholder": True})
        await self.env.conn.execute(
            f"UPDATE {tbl} SET arch = to_jsonb($1::text) WHERE id = $2",
            '{"a": 1}',
            rec.id,
        )
        self.assertEqual(await self._typeof(tbl, "arch", rec.id), "string")  # legacy shape

        await unwrap_double_encoded_json(self.env)

        # Repaired to a native object; idempotent second run leaves it alone.
        self.assertEqual(await self._typeof(tbl, "arch", rec.id), "object")
        await unwrap_double_encoded_json(self.env)
        self.assertEqual(await self._typeof(tbl, "arch", rec.id), "object")
        # Verify the stored value against DB truth (a raw read — the row was mutated via
        # raw SQL above, so the ORM identity cache would return the pre-mutation value;
        # a real migration runs in a cold process where that cache doesn't exist).
        row = await self.env.conn.fetchrow(f"SELECT {tbl}.arch AS a FROM {tbl} WHERE id = $1", rec.id)
        self.assertEqual(row["a"], {"a": 1})

    async def test_jde_unwrap_leaves_genuine_string_value(self):
        # A JSON field legitimately holding a scalar string is stored as a jsonb string
        # whose text is NOT parseable JSON — the migration must not touch it.
        UserFilter = get_model("UserFilter")
        tbl = UserFilter._table_name
        rec = await UserFilter.create(name="de_realstr", arch="just text")
        self.assertEqual(await self._typeof(tbl, "arch", rec.id), "string")
        await unwrap_double_encoded_json(self.env)
        self.assertEqual(await self._typeof(tbl, "arch", rec.id), "string")
        fresh = await UserFilter.filter(id=rec.id).first()
        self.assertEqual(fresh.arch, "just text")
