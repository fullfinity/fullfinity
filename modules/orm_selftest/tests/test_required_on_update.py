# SPDX-License-Identifier: Apache-2.0
"""A required field written empty by `update()` is refused at the write, labelled, as
`create()` refuses it. It used to be buffered and rejected at flush by the column's NOT NULL:
a driver error naming the column, raised wherever the flush landed.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k required_on_update
"""

from fullfinity.engine.base import ValidationError, get_model
from fullfinity.engine.testing import TestCase


class RequiredOnUpdateTest(TestCase):
    async def _spoke(self):
        hub = (await get_model("OrmHub").create(name="Hub"))[0]
        return (await get_model("OrmSpoke").create(name="Spoke", hub=hub.id))[0]

    async def test_clearing_a_required_relation_is_refused_with_its_label(self):
        spoke = await self._spoke()
        with self.assertRaises(ValidationError) as caught:
            await spoke.update(hub=None)
        self.assertIn("Hub", str(caught.exception))

    async def test_bulk_update_is_refused_too(self):
        spoke = await self._spoke()
        with self.assertRaises(ValidationError):
            await get_model("OrmSpoke").update([spoke], hub=None)

    async def test_a_number_written_blank_is_still_stored_as_zero(self):
        """Blank is 0 for a non-nullable number — a value the column takes, not a refusal."""
        spoke = await self._spoke()
        await spoke.update(quantity=None)
        OrmSpoke = get_model("OrmSpoke")
        await OrmSpoke.flush("OrmSpoke")
        fresh = await OrmSpoke.filter(id=spoke.id).bypass_cache().first()
        self.assertEqual(fresh.quantity, 0.0)
