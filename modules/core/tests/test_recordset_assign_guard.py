# SPDX-License-Identifier: Apache-2.0
"""The recordset handed to a compute (`self`) refuses a field assignment on the whole set.

Writing `self.<field> = value` in a compute without iterating (the "forgot the loop" bug)
would silently land on the first record only. The compute's `self` is a strict
`_ComputeRecordset`, whose `__setattr__` raises `CalculateAssignmentError` immediately — for a
single record or a batch alike — mirroring how create/update/delete hand you a write-strict
plain list.

An ordinary `RecordList` (a create/query result) is length-gated: a field write on a
SINGLE-record list still delegates to that record (the `x = await Model.create(...);
x.field = v; x.save()` convenience idiom — correct, it's the only record), but a field write
on a MULTI-record list raises, since it would silently land on the first and drop the rest.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import RecordList, _ComputeRecordset, CalculateAssignmentError


class _FakeRecord:
    # `total` is a model field; `note` is not (private/internal attribute).
    _fields = {"total": object()}

    def __init__(self):
        self.total = 0
        self.note = ""


class RecordsetAssignGuardTest(TestCase):
    async def test_compute_self_field_assignment_single_record_raises(self):
        # The point: it fails even for one record (no silent single-record pass).
        rs = _ComputeRecordset([_FakeRecord()])
        with self.assertRaises(CalculateAssignmentError):
            rs.total = 5

    async def test_compute_self_field_assignment_multi_record_raises(self):
        rs = _ComputeRecordset([_FakeRecord(), _FakeRecord()])
        with self.assertRaises(CalculateAssignmentError):
            rs.total = 5

    async def test_compute_self_non_field_attribute_still_delegates(self):
        a, b = _FakeRecord(), _FakeRecord()
        rs = _ComputeRecordset([a, b])
        rs.note = "hi"  # not in _fields → delegates to the first record
        self.assertEqual(a.note, "hi")

    async def test_per_record_assignment_is_unaffected(self):
        # The correct idiom: iterate; `record` is a single instance, not the recordset.
        a, b = _FakeRecord(), _FakeRecord()
        for record in _ComputeRecordset([a, b]):
            record.total = 9
        self.assertEqual((a.total, b.total), (9, 9))

    async def test_plain_recordlist_single_record_delegates_field_write(self):
        # The create/query-result convenience idiom must keep working for ONE record.
        a = _FakeRecord()
        rl = RecordList([a])
        rl.total = 7  # len == 1 → delegates to that record
        self.assertEqual(a.total, 7)

    async def test_plain_recordlist_multi_record_field_write_raises(self):
        # Writing a field on a set of MANY would silently drop records → refuse.
        a, b = _FakeRecord(), _FakeRecord()
        rl = RecordList([a, b])
        with self.assertRaises(CalculateAssignmentError):
            rl.total = 7
        self.assertEqual(a.total, 0)  # nothing written

    async def test_plain_recordlist_multi_record_non_field_still_delegates(self):
        # Non-field/private attributes still delegate even for a multi-record list.
        a, b = _FakeRecord(), _FakeRecord()
        rl = RecordList([a, b])
        rl.note = "hi"  # not in _fields → delegates to the first record
        self.assertEqual(a.note, "hi")


class RecordListBulkMutationTest(TestCase):
    """update()/delete()/save() on a RecordList operate on EVERY record, not just the first
    (they used to fall through __getattr__ to self[0] and silently mutate only one)."""

    async def test_update_writes_every_record(self):
        Contact = get_model("Contact")
        recs = await Contact.create([{"name": "Bulk A"}, {"name": "Bulk B"}])
        self.assertEqual(len(recs), 2)
        await recs.update(name="Bulk Shared")
        refetched = await Contact.filter(id__in=recs.ids).order_by("id ASC").all()
        self.assertEqual([r.name for r in refetched], ["Bulk Shared", "Bulk Shared"])

    async def test_delete_removes_every_record(self):
        Contact = get_model("Contact")
        recs = await Contact.create([{"name": "Del A"}, {"name": "Del B"}])
        ids = recs.ids
        await recs.delete()
        remaining = await Contact.filter(id__in=ids).all()
        self.assertEqual(len(remaining), 0)

    async def test_single_record_update_still_works(self):
        # The single-record convenience path is unchanged.
        Contact = get_model("Contact")
        rec = await Contact.create(name="Solo")
        await rec.update(name="Solo Renamed")
        refetched = await Contact.filter(id=rec.ids[0]).first()
        self.assertEqual(refetched.name, "Solo Renamed")
