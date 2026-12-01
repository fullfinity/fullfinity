# SPDX-License-Identifier: Apache-2.0
"""A compute method that RAISES must never be swallowed silently — on ANY path.

`hydrate_calculated_fields` used to catch any exception from a compute method and default
the un-produced fields to None with no signal. That made a broken compute invisible: on a
save the stored field silently went stale/None while the write "succeeded"; on a display
render the cell silently showed None. A compute that raises is a genuine bug, the same
class as one that forgets to assign a field (which the dispatcher's CalculateAssignmentError
post-condition already surfaces on every path). So the exception now PROPAGATES everywhere
— read and write alike — after scrubbing any seeded `_STRICT_UNSET` sentinel it left behind.

Exercised by injecting a throwaway raising compute onto a real registered model, since no
production compute raises on purpose.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, Integer
from fullfinity.engine.models import RecordList, _STRICT_UNSET


class ComputeRaisePropagationTest(TestCase):
    _FIELD = "_test_boom"
    _METHOD = "_test_boom_compute"

    async def _inject_raising_compute(self):
        """Add a store=False computed field whose method raises, onto the composed Contact
        class, and return one Contact INSTANCE carrying it. Cleaned up in the test's finally."""
        Contact = get_model("Contact")

        def _boom(self):  # runs against the recordset; raise before assigning anything
            raise RuntimeError("compute boom")

        _boom.calculate_dependencies = ("id",)
        setattr(Contact, self._METHOD, _boom)
        Contact._fields[self._FIELD] = Integer(calculate=self._METHOD, store=False)

        record = (await Contact.create(name="Boom Probe"))[0]  # create() returns a RecordList
        return Contact, record

    def _remove_raising_compute(self, model_cls):
        model_cls._fields.pop(self._FIELD, None)
        if hasattr(model_cls, self._METHOD):
            delattr(model_cls, self._METHOD)

    async def test_raising_compute_propagates(self):
        # The shared path every caller (read hydration AND write recompute) routes through.
        model_cls, record = await self._inject_raising_compute()
        try:
            with self.assertRaises(RuntimeError):
                await RecordList([record]).hydrate_calculated_fields(only_fields={self._FIELD})
        finally:
            self._remove_raising_compute(model_cls)

    async def test_sentinel_scrubbed_on_raise(self):
        # Even as it propagates, a seeded _STRICT_UNSET must never survive in _data.
        model_cls, record = await self._inject_raising_compute()
        try:
            try:
                await RecordList([record]).hydrate_calculated_fields(only_fields={self._FIELD})
            except RuntimeError:
                pass
            self.assertTrue(record._data.get(self._FIELD, None) is not _STRICT_UNSET)
        finally:
            self._remove_raising_compute(model_cls)
