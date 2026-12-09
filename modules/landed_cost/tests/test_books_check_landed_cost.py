# SPDX-License-Identifier: Apache-2.0
"""Books check: a validated landed cost puts on the goods exactly what it charges.

Run:
    ./fullfinity-server -c config.yaml test --module landed_cost -k test_books_check_landed_cost
"""

from fullfinity.engine.base import UserError, get_model

from fullfinity.modules.landed_cost.tests.test_landed_cost_valuation import LandedCostValuationBase


class TestBooksCheckLandedCost(LandedCostValuationBase):
    async def _findings(self, check):
        found = await get_model("BooksCheck").run(self.company.id)
        return found, [item for item in found if item["check"] == check]

    async def test_a_validated_landed_cost_reconciles(self):
        await self._variant("FIFO")
        receipt = await self._receive(10, 10.0)
        await self._landed_cost(receipt, 50.0)
        found, _ = await self._findings("Landed cost allocations")
        self.assertEqual(found, [])

    async def test_an_allocation_that_does_not_add_up_is_reported(self):
        await self._variant("FIFO")
        receipt = await self._receive(10, 10.0)
        landed_cost = await self._landed_cost(receipt, 50.0)
        allocation = await get_model("LandedCostAllocation").filter(landed_cost=landed_cost.id).first()
        await allocation.update(additional_cost=allocation.additional_cost - 1.0)
        _found, allocations = await self._findings("Landed cost allocations")
        self.assertEqual(len(allocations), 1, _found)
        self.assertEqual(allocations[0]["record_ids"], [landed_cost.id])
        self.assertAlmostEqual(allocations[0]["first"], 50.0, places=2)
        self.assertAlmostEqual(allocations[0]["second"], 49.0, places=2)

    async def test_a_line_that_cannot_be_split_is_not_silently_dropped(self):
        """Duty split by weight over goods that weigh nothing has no basis to split on. It
        used to validate anyway: the duty never reached the goods' cost while the entry
        credited it in full, so stock valuation ran 20 ahead of the cost ledger — which
        this checker found (Σ layers 150 vs valuation account 170)."""
        await self._variant("FIFO")
        receipt = await self._receive(10, 10.0)
        LandedCost = get_model("LandedCost")
        LandedCostLine = get_model("LandedCostLine")
        landed_cost = await LandedCost.create(company=self.company, applies_to="Receipts", currency=self.currency)
        await landed_cost.update(transfers=[["link", receipt.id]])
        await LandedCostLine.create(
            landed_cost=landed_cost.id, description="Freight", amount=50.0,
            split_method="By Value", account=self.freight.id,
        )
        await LandedCostLine.create(
            landed_cost=landed_cost.id, description="Duty", amount=20.0,
            split_method="By Weight", account=self.freight.id,
        )
        with self.assertRaises(UserError):
            await landed_cost.action_validate()
        landed_cost = await LandedCost.filter(id=landed_cost.id).first()
        self.assertEqual(landed_cost.state, "Draft")
        self.assertEqual(await get_model("BooksCheck").run(self.company.id), [])
