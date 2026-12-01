# SPDX-License-Identifier: Apache-2.0
"""RecordList.fetch_related must hydrate EVERY record, not just self[0].

RecordList delegates attribute access to self[0] for single-record convenience, and defines
batch update/delete/save/hydrate_calculated_fields so a *set* operation touches every record.
fetch_related must do the same: without a batch definition, `RecordList(recs).fetch_related(x)`
falls through to `recs[0].fetch_related(x)` and hydrates only the first record — leaving the
rest with raw FK ids, so a later `rec.<relation>` raises "not fetched" on every record but the
first (the crash `compute_stock_status` hit via `RecordList(candidates).fetch_related(...)`).
This only surfaces when the related record isn't already in the identity map (a cold cache),
which is why it hid behind queries that pre-populate via prefetch_related.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.models import RecordList, Model


class TestRecordListFetchRelated(TestCase):
    async def test_fetch_related_hydrates_all_records_cold_cache(self):
        env = env_ctx.get()
        Contact = get_model("Contact")

        parent = (await Contact.create(name="FR Batch Parent"))[0]
        children = await Contact.create([{"name": f"FR Batch Child {i}", "parent": parent.id} for i in range(4)])
        child_ids = [c.id for c in children]

        # Cold cache: the parent must NOT be in the identity map, so fetch_related takes the
        # fetch-and-assign path — the one that only reached self[0] before the fix.
        env.reset_identity_map()
        fresh = await Contact.filter(id__in=child_ids).skip_calculated_fields().all()
        self.assertEqual(len(fresh), 4)

        await RecordList(fresh).fetch_related("parent")

        hydrated = [c for c in fresh if isinstance(c._data.get("parent"), Model)]
        self.assertEqual(
            len(hydrated),
            len(fresh),
            "RecordList.fetch_related must hydrate the relation on ALL records, not just the first",
        )
        for c in fresh:
            self.assertEqual(c._data["parent"].id, parent.id)

    async def test_fetch_related_nested_path_across_set(self):
        # Nested path (a__b) must resolve across the whole set too — the compute_stock_status
        # shape (RecordList(lines).fetch_related("order__warehouse")).
        env = env_ctx.get()
        Contact = get_model("Contact")

        grandparent = (await Contact.create(name="FR GP"))[0]
        parent = (await Contact.create(name="FR P", parent=grandparent.id))[0]
        children = await Contact.create([{"name": f"FR C {i}", "parent": parent.id} for i in range(3)])
        child_ids = [c.id for c in children]

        env.reset_identity_map()
        fresh = await Contact.filter(id__in=child_ids).skip_calculated_fields().all()

        await RecordList(fresh).fetch_related("parent__parent")

        for c in fresh:
            self.assertIsInstance(c._data.get("parent"), Model)
            self.assertEqual(c._data["parent"]._data.get("parent").id, grandparent.id)
