# SPDX-License-Identifier: Apache-2.0
"""A rental unit swapped out for a fault goes to maintenance, and is not rentable meanwhile.

Run with:
    ./fullfinity-server -c config.yaml test --module rental_maintenance
"""
from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now

from fullfinity.modules.rental.tests.test_rental_lifecycle import RentalTestBase


class RentalMaintenanceTest(RentalTestBase):
    async def setUp(self):
        await super().setUp()
        self.Equipment = get_model("Equipment")
        self.Request = get_model("MaintenanceRequest")

    async def _fleet(self, units=2):
        variant = await self._rentable(name="Maintained Compressor", quantity=float(units))
        equipment = [
            (await self.Equipment.create(name=f"Compressor #{n}", rental_variant=variant.id))[0]
            for n in range(1, units + 1)
        ]
        return variant, equipment

    async def test_a_unit_swapped_out_for_a_fault_goes_to_maintenance(self):
        variant, (first, _second) = await self._fleet()
        order, _ = await self._order(variant=variant, qty=1.0, start=utc_now() - timedelta(days=1))
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        line = await self._line(order)

        Wizard = get_model("RentalSwapWizard")
        wizard = await Wizard.new({
            "rental_line": line.id, "quantity_out": 1.0, "quantity": 1.0, "return_condition": "Damaged",
            "note": "Pressure valve leaking", "send_to_maintenance": True, "equipment": first.id,
        }, ctx={"active_id": line.id})
        await wizard.action_confirm_swap()

        requests = await self.Request.filter(equipment=first.id).all()
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].maintenance_type, "Corrective")
        self.assertIn(order.name, requests[0].name)
        self.assertEqual((await self.Equipment.filter(id=first.id).first()).state, "Under Maintenance")

    async def test_a_unit_under_maintenance_is_not_available_to_rent(self):
        variant, (first, _second) = await self._fleet()
        window = (self.start, self.end)
        self.assertEqual(await self.RentalReservation.available_quantity(variant, *window), 2.0)
        await self.Request.create(name="Seized motor", equipment=first.id, maintenance_type="Corrective")
        self.assertEqual(await self.RentalReservation.available_quantity(variant, *window), 1.0)

    async def test_the_only_unit_on_record_is_proposed_as_the_one_coming_back(self):
        variant, (only,) = await self._fleet(units=1)
        order, _ = await self._order(variant=variant, qty=1.0, start=utc_now() - timedelta(days=1))
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        line = await self._line(order)
        defaults = await get_model("RentalSwapWizard")._default_get({"active_id": line.id})
        self.assertEqual(defaults["equipment"].id, only.id)

    async def test_a_rental_user_without_maintenance_rights_can_still_swap(self):
        variant, _fleet = await self._fleet()
        order, _ = await self._order(variant=variant, qty=1.0, start=utc_now() - timedelta(days=1))
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        line = await self._line(order)
        async with self.act_as_role("rental_manager_group"):
            wizard = await get_model("RentalSwapWizard").new(
                {"rental_line": line.id, "quantity_out": 1.0, "quantity": 1.0}, ctx={"active_id": line.id})
            await wizard.action_confirm_swap()
        self.assertEqual((await self.RentalOrderLine.filter(id=line.id).first()).qty_out, 1.0)
