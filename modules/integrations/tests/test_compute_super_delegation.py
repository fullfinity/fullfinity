# SPDX-License-Identifier: Apache-2.0
"""A compute can be extended with plain zero-argument ``super()``, like any other method.

A compute is dispatched as ``func(recordset)`` — a plain call, not a bound method — so the
object arriving as ``self`` is a recordset wrapper rather than a model instance. Zero-arg
``super()`` resolves against the class the method was *written* in and requires ``self`` to be
an instance of it, so without help it fails with "obj must be an instance or subtype of type".

That mattered because it is invisible until runtime and silent when half-fixed: an override
that gives up on ``super()`` and just assigns for every record does not crash — it quietly
discards whatever every other module's override decided, and the loss surfaces much later as
a field with the wrong value. It had already produced one documented workaround in the tree
(``PurchaseOrder._recompute_bill_status``, split out purely so a bridge could re-register the
compute without delegating) before this was fixed.

The fix is the same one the classmethod dispatch path already carries, where ``_model_class_of``
replaced ``type(record)`` for exactly this reason: report the COMPOSED model class. Three
dispatch paths construct the ``self`` a compute sees — ``_ComputeRecordset`` (two sites in
models.py) and ``ColumnarRecordset.hydrate_computed`` — and all three must answer with the
composed class or delegation breaks on whichever path a given read happens to take. That last
part is why this test asserts through a real query: the columnar path is the one an ordinary
``filter(...).first()`` uses, and it was missed by the first attempt at this fix.

Normal instance methods were never affected — they are called on a real record.

This is an engine test living in integrations because it asserts through `Integration`, the
real overridden compute in the tree. It sat in core, which does not depend on integrations,
so a scoped `test --module core` run errored on the missing model instead of running it.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ComputeSuperDelegationTest(TestCase):
    async def test_super_binds_inside_a_compute(self):
        """The shape a module extending another module's compute writes.

        `Integration.calc_supports_enable` is overridden by the Google and Microsoft provider
        modules using plain `super()`; reading the field exercises the delegation end to end.
        """
        Integration = get_model("Integration")
        record = await Integration.create(name="Delegation Probe", identifier="test_delegation_probe")
        # Reading through the record accessor and through a query take different dispatch
        # paths — both must resolve `super()`.
        self.assertTrue(await record[0].supports_enable)

        queried = await Integration.filter(identifier="test_delegation_probe").with_fields(
            "id", "supports_enable"
        ).get()
        self.assertTrue(queried.supports_enable)

    async def test_recordset_assignment_still_refused(self):
        """The wrapper's real job is unchanged: assigning a field on the SET, rather than on a
        record, still raises instead of silently writing only the first record."""
        from fullfinity.engine.models import CalculateAssignmentError, _ComputeRecordset

        Integration = get_model("Integration")
        await Integration.create(name="Strictness Probe", identifier="test_strictness_probe")
        records = await Integration.filter(identifier="test_strictness_probe").all()

        strict = _ComputeRecordset(records)
        with self.assertRaises(CalculateAssignmentError):
            strict.name = "written to the set, not a record"

    async def test_type_is_unchanged_so_internal_checks_still_hold(self):
        """Reporting the composed class must not disturb `type()`-based checks — those are what
        the strictness guard and the framework's own isinstance tests rely on."""
        from fullfinity.engine.models import RecordList, _ComputeRecordset

        Integration = get_model("Integration")
        await Integration.create(name="Type Probe", identifier="test_type_probe")
        records = await Integration.filter(identifier="test_type_probe").all()

        strict = _ComputeRecordset(records)
        self.assertTrue(type(strict) is _ComputeRecordset)
        self.assertTrue(isinstance(strict, RecordList))
