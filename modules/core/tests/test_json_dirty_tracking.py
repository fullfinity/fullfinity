# SPDX-License-Identifier: Apache-2.0
"""In-place mutation of a stored JSON field is detected as dirty and persisted.

Regression lock for the dirty-tracking footgun: `_original_data` used to be a *shallow*
copy of the loaded row, so a mutable JSON value (list/dict) was shared between the live
`_data` and the baseline. Mutating it in place — `self.tags.append(x)`, `self.cfg[k] = v`,
or the `x = self.tags or []; x.append(...); self.tags = x` idiom — mutated both sides at
once, so `get_dirty_fields` saw no change and the write silently vanished. The baseline
now deep-copies JSON columns (see `snapshot_original_data`), so in-place mutation is a
real, detectable change.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k JsonDirtyTracking
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestJsonDirtyTracking(TestCase):
    async def _reload(self, model, rec_id):
        return await model.filter(id=rec_id).first()

    async def test_dict_in_place_key_assignment_persists(self):
        UserFilter = get_model("UserFilter")
        rec = await UserFilter.create(name="jdt_dict", arch={"a": 1})
        # Fresh load so arch is the DB-deserialized object (shares no ref with create()).
        rec = await self._reload(UserFilter, rec.id)
        rec.arch["b"] = 2  # in-place mutation, no reassignment
        await rec.save()
        fresh = await self._reload(UserFilter, rec.id)
        self.assertEqual(fresh.arch, {"a": 1, "b": 2})

    async def test_list_in_place_append_persists(self):
        UserFilter = get_model("UserFilter")
        rec = await UserFilter.create(name="jdt_list", arch=[1, 2])
        rec = await self._reload(UserFilter, rec.id)
        rec.arch.append(3)  # in-place mutation, no reassignment
        await rec.save()
        fresh = await self._reload(UserFilter, rec.id)
        self.assertEqual(fresh.arch, [1, 2, 3])

    async def test_alias_mutate_reassign_same_ref_persists(self):
        # The exact shape of the webhook_log bug: alias the field, mutate the alias,
        # reassign the same reference. Without the deep-copied baseline this never saved.
        UserFilter = get_model("UserFilter")
        rec = await UserFilter.create(name="jdt_alias", arch=["x"])
        rec = await self._reload(UserFilter, rec.id)
        log = rec.arch or []
        log.append("y")
        rec.arch = log
        await rec.save()
        fresh = await self._reload(UserFilter, rec.id)
        self.assertEqual(fresh.arch, ["x", "y"])

    async def test_unmutated_json_is_not_spuriously_written(self):
        # The deep-copy must not cause phantom writes: loading and re-saving an
        # untouched record leaves the JSON value byte-for-byte identical.
        UserFilter = get_model("UserFilter")
        rec = await UserFilter.create(name="jdt_noop", arch={"k": [1, 2, 3]})
        rec = await self._reload(UserFilter, rec.id)
        await rec.save()  # no mutation
        fresh = await self._reload(UserFilter, rec.id)
        self.assertEqual(fresh.arch, {"k": [1, 2, 3]})
