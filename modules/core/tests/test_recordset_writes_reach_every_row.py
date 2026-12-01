# SPDX-License-Identifier: Apache-2.0
"""A write handed a SET must reach every record in it — never just the first.

A columnar page reports its model as its `__class__` (so `isinstance(page, Model)` is True,
which every relational write depends on). Two things followed from that, both silent:

  * the hybrid classmethod dispatcher asked "is this one record?" BEFORE "is this a set?",
    so a page was wrapped into a one-element list and the id read off it was ROW 0's —
    `Model.delete(page)`, and therefore `filter(...).delete()`, removed one row of four
    and reported success;
  * the page had no set-level `update`/`delete`/`save` of its own (only `fetch_related`),
    so those fell through `__getattr__` to row 0 — the exact footgun `RecordList` defines
    its own copies to prevent.

Neither raised. `Group.filter(...).delete()` on a user's junction rows left three of four
behind, which is how re-pointing the Default User Template at a narrower group left the
administrative ones attached.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k RecordsetWrites
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.columnar import ColumnarRecordset
from fullfinity.engine.models import RecordList
from fullfinity.engine.testing import TestCase

_SEQ = [0]


class RecordsetWritesTest(TestCase):
    """Exercised on the user/group junction: a real M2M with more rows than one."""

    async def _rows(self, count=4):
        """A user carrying `count` junction rows. Returns (user_id, spare_group_id)."""
        User, Group = get_model("User"), get_model("Group")
        FkUserGroup = get_model("FkUserGroup")
        _SEQ[0] += 1
        user = await User.create(
            name="Recordset Probe", email=f"recordset-probe-{_SEQ[0]}@example.com",
            timezone="UTC", hashed_password="x",
        )
        user_id = user[0].id
        groups = list(await Group.filter().all())
        self.assertGreater(len(groups), count, "need more groups than junction rows")
        # A created user is seeded from the template — clear that, so the count is exact.
        await self.env.conn.execute("DELETE FROM fkusergroup WHERE user_id = $1", user_id)
        for group in groups[:count]:
            await FkUserGroup.create(user=user_id, group=group.id)
        return user_id, groups[-1].id

    async def _row_count(self, user_id):
        return await self.env.conn.fetchval(
            "SELECT count(*) FROM fkusergroup WHERE user_id = $1", user_id
        )

    async def _rows_on_group(self, user_id, group_id):
        return await self.env.conn.fetchval(
            "SELECT count(*) FROM fkusergroup WHERE user_id = $1 AND group_id = $2",
            user_id, group_id,
        )

    async def test_a_query_really_returns_a_columnar_page(self):
        """Anchors the rest: these assertions only mean something while `.all()` pages."""
        FkUserGroup = get_model("FkUserGroup")
        user_id, _ = await self._rows()
        records = await FkUserGroup.filter(user=user_id).all()
        self.assertIsInstance(records, ColumnarRecordset)
        self.assertEqual(len(records), 4)
        # The property that made the bug possible — kept, and now harmless.
        self.assertIsInstance(records, FkUserGroup)

    # --- delete ---------------------------------------------------------------

    async def test_queryset_delete_removes_every_match(self):
        """The shape almost every caller writes."""
        FkUserGroup = get_model("FkUserGroup")
        user_id, _ = await self._rows()
        await FkUserGroup.filter(user=user_id).delete()
        self.assertEqual(await self._row_count(user_id), 0)

    async def test_classmethod_delete_handed_a_page_removes_every_row(self):
        FkUserGroup = get_model("FkUserGroup")
        user_id, _ = await self._rows()
        await FkUserGroup.delete(await FkUserGroup.filter(user=user_id).all())
        self.assertEqual(await self._row_count(user_id), 0)

    async def test_page_delete_removes_every_row(self):
        FkUserGroup = get_model("FkUserGroup")
        user_id, _ = await self._rows()
        records = await FkUserGroup.filter(user=user_id).all()
        await records.delete()
        self.assertEqual(await self._row_count(user_id), 0)

    async def test_classmethod_delete_handed_a_plain_list_removes_every_row(self):
        FkUserGroup = get_model("FkUserGroup")
        user_id, _ = await self._rows()
        await FkUserGroup.delete(list(await FkUserGroup.filter(user=user_id).all()))
        self.assertEqual(await self._row_count(user_id), 0)

    async def test_recordlist_delete_removes_every_row(self):
        FkUserGroup = get_model("FkUserGroup")
        user_id, _ = await self._rows()
        await RecordList(list(await FkUserGroup.filter(user=user_id).all())).delete()
        self.assertEqual(await self._row_count(user_id), 0)

    # --- update ---------------------------------------------------------------

    async def test_queryset_update_writes_every_match(self):
        FkUserGroup = get_model("FkUserGroup")
        user_id, spare = await self._rows()
        await FkUserGroup.filter(user=user_id).update(group=spare)
        self.assertEqual(await self._rows_on_group(user_id, spare), 4)

    async def test_classmethod_update_handed_a_page_writes_every_row(self):
        FkUserGroup = get_model("FkUserGroup")
        user_id, spare = await self._rows()
        await FkUserGroup.update(await FkUserGroup.filter(user=user_id).all(), group=spare)
        self.assertEqual(await self._rows_on_group(user_id, spare), 4)

    async def test_page_update_writes_every_row(self):
        FkUserGroup = get_model("FkUserGroup")
        user_id, spare = await self._rows()
        records = await FkUserGroup.filter(user=user_id).all()
        await records.update(group=spare)
        self.assertEqual(await self._rows_on_group(user_id, spare), 4)

    # --- the single-record path the dispatcher must still handle ---------------

    async def test_one_record_passed_classmethod_style_still_works(self):
        """`/api/execute` calls every action as `method(instance)` with ONE record — the
        case the wrap exists for. It must survive being demoted to the `elif`."""
        FkUserGroup = get_model("FkUserGroup")
        user_id, _ = await self._rows(count=1)
        one = await FkUserGroup.filter(user=user_id).first()
        self.assertFalse(isinstance(one, ColumnarRecordset))
        await FkUserGroup.delete(one)
        self.assertEqual(await self._row_count(user_id), 0)

    async def test_a_single_row_page_is_treated_as_the_set_it_is(self):
        """`create()` hands back a page even for one record; it must not read as a record."""
        FkUserGroup = get_model("FkUserGroup")
        user_id, _ = await self._rows(count=1)
        await FkUserGroup.delete(await FkUserGroup.filter(user=user_id).all())
        self.assertEqual(await self._row_count(user_id), 0)


class RecordCollectionsCarryTheSetWritesTest(TestCase):
    """Every representation of "a set of records" must define the set-level writes itself.

    Three live at once — a columnar page from the query path, a `RecordList` from
    `create()`, a plain list from a relation — and each one that delegates attribute access
    to its first row will silently write ONE record unless it overrides these. That is not a
    property anyone can be expected to remember when adding a fourth: the page went years
    with `fetch_related` and without `update`/`delete`/`save`, and nothing said so.

    Pinned against `RECORD_COLLECTIONS`, which is already the engine's single answer to
    "what counts as a collection of records".
    """

    #: `list` is exempt — it has no attribute delegation, so there is nothing to fall through
    #: to. The rule is for types that answer as their first row.
    _DELEGATING = tuple(t for t in __import__(
        "fullfinity.engine.models", fromlist=["RECORD_COLLECTIONS"]
    ).RECORD_COLLECTIONS if t is not list)

    async def test_every_delegating_collection_defines_the_set_writes(self):
        missing = {}
        for collection in self._DELEGATING:
            absent = [
                name for name in ("update", "delete", "save", "fetch_related")
                if name not in vars(collection)
            ]
            if absent:
                missing[collection.__name__] = absent
        self.assertEqual(
            missing, {},
            "these record collections delegate attribute access to their first row but do "
            "not define the set-level writes, so a bulk call would silently reach one "
            "record: " + repr(missing),
        )

    async def test_recordlist_is_covered_too(self):
        """RecordList reaches the check as a `list` subclass, not via `_DELEGATING`."""
        for name in ("update", "delete", "save", "fetch_related"):
            self.assertIn(name, vars(RecordList), f"RecordList lost its set-level {name}")
