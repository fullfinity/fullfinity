# SPDX-License-Identifier: Apache-2.0
"""A batch is Done only when its transfers really validated.

Closing a batch validates each of its transfers. A transfer that refused (a lot to enter,
stock gone) was caught with `except Exception: pass`, and the batch was marked Done anyway —
a completed batch whose goods never moved. Now the refusal stops the close, with its reason.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k test_batch_done_needs
"""
from unittest import mock

from fullfinity.engine.base import UserError, get_model

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.inventory.tests.test_pick_optimization import PickOptimizationBase


class TestBatchDoneNeedsValidatedTransfers(PickOptimizationBase):
    async def test_a_transfer_that_will_not_validate_keeps_the_batch_open(self):
        picker = await self.ensure_admin_user()
        self.act_as(picker)
        variant = await self._variant("Batch Close Product")
        loc = await self._bin("Batch Close Bin", posx=1)
        await self.StockLevel.create(product_variant=variant, location=loc, quantity=10)
        transfer = await self._delivery(variant, loc)

        batch = await self._batch([transfer])
        await batch.action_confirm()
        await batch.action_start()
        await batch.action_pick_all()

        async def refuses(self, *args, **kwargs):
            raise UserError("Enter the lot for every line before validating.")

        Transfer = get_model("Transfer")
        with mock.patch.object(Transfer, "action_validate", refuses):
            with self.assertRaises(UserError):
                await batch.action_done()

        fresh = await self.PickingBatch.filter(id=batch.id).first()
        self.assertNotEqual(fresh.state, "Done", "the batch closed though its transfer never validated")
