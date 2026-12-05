# SPDX-License-Identifier: Apache-2.0
"""What a work centre actually achieved, and what else could have done the work.

Three things were being recorded and never added up: how long an operation was expected
to take against how long it did, what had to be thrown away, and — once downtime exists
at all — how much of the planned time the machine could run. And a routing could only
name one machine, so a shop with three identical presses queued every order on one of
them while the other two stood idle.
"""

from datetime import timedelta

from fullfinity.engine.base import get_model, ValidationError
from fullfinity.engine.utils import utc_now
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class DowntimeBase(MRPTestBase):
    async def setUp(self):
        await super().setUp()
        Reason = get_model("WorkCenterDowntimeReason")
        self.reason = await Reason.filter(name="Breakdown").first()
        if not self.reason:
            self.reason = await Reason.create(name="Breakdown", sequence=10)

    async def _stop(self, work_center, start, end=None):
        Downtime = get_model("WorkCenterDowntime")
        return await Downtime.create(
            work_center=work_center,
            reason=self.reason,
            date_start=start,
            date_end=end,
        )


class TestDowntimeStopsPlanning(DowntimeBase):

    async def test_a_machine_that_is_down_is_not_planned_into(self):
        """Availability was the point of recording a stop; not scheduling onto a broken
        machine is the part that saves somebody a wasted morning."""
        now = utc_now().replace(microsecond=0)
        await self._stop(self.wc_assembly, now, now + timedelta(hours=6))

        slot = await self.wc_assembly.find_next_available_slot(
            after_dt=now, duration_minutes=60
        )
        self.assertIsNotNone(slot)
        self.assertGreaterEqual(slot[0], now + timedelta(hours=6))

    async def test_a_stop_that_has_not_been_closed_is_still_happening(self):
        now = utc_now().replace(microsecond=0)
        await self._stop(self.wc_assembly, now)

        bands = await self.wc_assembly.downtime_bands(now, now + timedelta(days=1))
        self.assertEqual(len(bands), 1)
        self.assertEqual(bands[0][1], now + timedelta(days=1))

    async def test_a_stop_blocks_every_unit_not_just_one(self):
        """Capacity is how many jobs run at once; a breakdown is not one job fewer."""
        await self.wc_assembly.update(capacity=3.0)
        now = utc_now().replace(microsecond=0)
        await self._stop(self.wc_assembly, now, now + timedelta(hours=4))

        slot = await self.wc_assembly.find_next_available_slot(
            after_dt=now, duration_minutes=30
        )
        self.assertGreaterEqual(slot[0], now + timedelta(hours=4))

    async def test_a_work_centre_reports_that_it_is_down(self):
        now = utc_now()
        await self._stop(self.wc_assembly, now)
        await self.wc_assembly.compute_is_down()
        self.assertTrue(self.wc_assembly.is_down)

    async def test_a_stop_cannot_end_before_it_began(self):
        now = utc_now()
        with self.assertRaises(ValidationError):
            await self._stop(self.wc_assembly, now, now - timedelta(hours=1))


class TestEffectiveness(DowntimeBase):

    async def test_a_new_work_centre_is_not_reported_as_broken(self):
        """An unmeasured term is 100%, not 0% — reporting zero for a machine nobody has
        recorded anything against makes every fresh install look like a disaster."""
        await self.wc_assembly.compute_oee()
        self.assertEqual(self.wc_assembly.oee, 100.0)

    async def test_time_lost_to_stops_lowers_availability(self):
        now = utc_now()
        await self._stop(self.wc_assembly, now - timedelta(days=2), now - timedelta(days=1))

        await self.wc_assembly.compute_oee()
        self.assertLess(self.wc_assembly.oee_availability, 100.0)
        self.assertGreater(self.wc_assembly.oee_availability, 0.0)

    async def test_running_over_the_estimate_lowers_performance(self):
        WorkOrder = get_model("WorkOrder")
        now = utc_now()
        mo = await self._create_and_confirm_mo(quantity=1.0)
        wo = await WorkOrder.filter(
            manufacturing_order=mo.id, work_center=self.wc_assembly.id
        ).first()
        # Took twice as long as the routing said.
        await wo.update(
            state="Done",
            expected_duration=60.0,
            actual_start=now - timedelta(hours=2),
            actual_end=now,
            qty_produced=1.0,
        )

        await self.wc_assembly.compute_oee()
        self.assertLess(self.wc_assembly.oee_performance, 100.0)

    async def test_scrap_booked_against_an_operation_lowers_quality(self):
        """Scrap recorded against the ORDER says a run went wrong; recorded against the
        operation it says which machine did it, which is the only way this term exists."""
        WorkOrder = get_model("WorkOrder")
        ScrapOrder = get_model("ScrapOrder")
        now = utc_now()

        mo = await self._create_and_confirm_mo(quantity=10.0)
        wo = await WorkOrder.filter(
            manufacturing_order=mo.id, work_center=self.wc_assembly.id
        ).first()
        await wo.update(
            state="Done",
            expected_duration=60.0,
            actual_start=now - timedelta(hours=1),
            actual_end=now,
            qty_produced=9.0,
        )
        await ScrapOrder.create(
            product_variant=self.finished_variant,
            quantity=1.0,
            source_location=self.stock_location,
            manufacturing_order=mo,
            work_order=wo,
            state="Done",
            scrap_date=now,
        )

        await self.wc_assembly.compute_oee()
        self.assertAlmostEqual(self.wc_assembly.oee_quality, 90.0, places=0)


class TestByproductCostShare(MRPTestBase):

    async def setUp(self):
        await super().setUp()
        BomLine = get_model("BomLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.offcut_product = await Product.create(
            name="Offcut", track_inventory=True, company=self.company
        )
        self.offcut_variant = await ProductVariant.filter(
            product=self.offcut_product, active=True
        ).first()
        self.offcut_line = await BomLine.create(
            bom=self.bom,
            component_variant=self.offcut_variant,
            quantity=1.0,
            sequence=30,
            is_byproduct=True,
        )

    async def test_shares_beyond_the_whole_run_are_refused(self):
        BomLine = get_model("BomLine")
        second = await BomLine.create(
            bom=self.bom,
            component_variant=self.comp_b_variant,
            quantity=1.0,
            sequence=40,
            is_byproduct=True,
            cost_share=60.0,
        )
        with self.assertRaises(ValidationError):
            await self.offcut_line.update(cost_share=50.0)

    async def test_a_share_outside_a_percentage_is_refused(self):
        with self.assertRaises(ValidationError):
            await self.offcut_line.update(cost_share=140.0)

    async def test_the_product_keeps_whatever_the_byproducts_do_not_take(self):
        await self.offcut_line.update(cost_share=25.0)
        shares = await self.bom.byproduct_cost_shares(None)
        self.assertAlmostEqual(shares[self.offcut_line.id], 0.25, places=4)
        self.assertAlmostEqual(shares[None], 0.75, places=4)

    async def test_declaring_no_share_leaves_the_product_carrying_everything(self):
        """Which is the behaviour every bill had before the field existed."""
        shares = await self.bom.byproduct_cost_shares(None)
        self.assertAlmostEqual(shares[None], 1.0, places=4)
        self.assertNotIn(self.offcut_line.id, shares)

    async def test_the_bill_can_price_a_run(self):
        cost = await self.bom.build_cost(None, 1.0, currency=self.currency)
        self.assertGreaterEqual(cost, 0.0)


class TestAlternativeWorkCenters(MRPTestBase):

    async def setUp(self):
        await super().setUp()
        WorkCenter = get_model("WorkCenter")
        self.wc_assembly_two = await WorkCenter.create(
            name="Assembly Station 2",
            capacity=1.0,
            cost_per_hour=50.0,
            time_efficiency=100.0,
            company=self.company,
            currency=self.currency,
        )
        await self.op_assembly.update(
            alternative_work_centers=[["link", [self.wc_assembly_two.id]]]
        )

    async def test_the_alternatives_reach_the_work_order(self):
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        wo = await WorkOrder.filter(
            manufacturing_order=mo.id, bom_operation=self.op_assembly.id
        ).first()
        await wo.fetch_related("alternative_work_centers")
        self.assertEqual(
            [alt.id for alt in wo.alternative_work_centers], [self.wc_assembly_two.id]
        )

    async def test_a_busy_press_hands_the_work_to_an_idle_one(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        start = utc_now()

        first = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)
        second = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)
        await ManufacturingOrder.run_scheduled_planning()

        centres = set()
        for mo in (first, second):
            wo = await WorkOrder.filter(
                manufacturing_order=mo.id, bom_operation=self.op_assembly.id
            ).first()
            centres.add(wo.work_center_id)

        self.assertEqual(
            len(centres), 2,
            "two interchangeable machines were free and both orders queued on one",
        )

    async def test_a_routing_naming_no_alternative_plans_exactly_as_before(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0, scheduled_start=utc_now())
        await ManufacturingOrder.run_scheduled_planning()

        quality = await WorkOrder.filter(
            manufacturing_order=mo.id, bom_operation=self.op_quality.id
        ).first()
        self.assertEqual(quality.work_center_id, self.wc_quality.id)
