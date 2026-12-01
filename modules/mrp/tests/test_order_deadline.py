# SPDX-License-Identifier: Apache-2.0
"""What a manufacturing order OWES, kept rather than consumed.

Procurement worked the start date backwards from the demand date and then threw the
demand date away. Nothing on the order was a commitment after that: `scheduled_start` is
derived from the demand, `scheduled_end` is derived from `scheduled_start` plus the work
content, so both move whenever the plan moves. Two things were measuring against that
moving target — whether an order is late, and the lateness the planning add-on's solver
minimises, which was close to optimising against itself.
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now
from fullfinity.modules.mrp.tests.test_mrp import (
    MRPTestBase,
    TestOnOrderManufactureProcurement,
)


class TestTheDeadlineIsKept(MRPTestBase):

    async def test_an_order_raised_by_hand_owes_nobody_a_date(self):
        """Blank is the honest answer — inventing one would invent a commitment."""
        mo = await self._create_mo(quantity=1.0)
        self.assertIsNone(mo.date_deadline)

    async def test_a_backorder_is_still_owed_by_the_original_date(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        due = utc_now() + timedelta(days=5)
        mo = await self._create_and_confirm_mo(quantity=10.0)
        await mo.update(date_deadline=due)
        mo = await ManufacturingOrder.filter(id=mo.id).first()

        await mo.action_start()
        await self._produce(mo, 4.0)

        backorder = await ManufacturingOrder.filter(backorder_of=mo.id).first()
        self.assertIsNotNone(backorder, "producing short should leave a backorder")
        self.assertEqual(backorder.date_deadline, due)

    async def test_splitting_a_run_does_not_split_what_it_owes(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        due = utc_now() + timedelta(days=3)
        mo = await self._create_and_confirm_mo(quantity=10.0)
        await mo.update(date_deadline=due)
        mo = await ManufacturingOrder.filter(id=mo.id).first()

        await mo.split_off(4.0)

        for order in await ManufacturingOrder.filter(product_variant=self.finished_variant.id).all():
            self.assertEqual(order.date_deadline, due, f"{order.name} lost its deadline")

    async def test_merging_takes_the_earliest_deadline(self):
        """Merging is a convenience, not a renegotiation — the combined run cannot be
        owed later than the soonest order that went into it."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        soon = utc_now() + timedelta(days=2)
        later = utc_now() + timedelta(days=9)

        first = await self._create_mo(quantity=2.0)
        second = await self._create_mo(quantity=3.0)
        await first.update(date_deadline=later)
        await second.update(date_deadline=soon)
        first = await ManufacturingOrder.filter(id=first.id).first()
        second = await ManufacturingOrder.filter(id=second.id).first()

        await ManufacturingOrder.action_merge([first, second])

        merged = await ManufacturingOrder.filter(id=first.id).first()
        self.assertEqual(merged.quantity, 5.0)
        self.assertEqual(merged.date_deadline, soon)


class TestLatenessMeasuresTheCommitment(MRPTestBase):

    async def test_an_order_past_its_deadline_is_late(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        await mo.update(date_deadline=utc_now() - timedelta(days=1))
        mo = await ManufacturingOrder.filter(id=mo.id).first()

        await mo.compute_is_late()
        self.assertTrue(mo.is_late)

    async def test_an_order_running_late_is_late_whatever_state_it_is_in(self):
        """The old rule only counted an order nobody had STARTED. An order in progress
        past its due date is exactly the one a planner needs to see."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        await mo.update(date_deadline=utc_now() - timedelta(days=1))
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.action_start()
        mo = await ManufacturingOrder.filter(id=mo.id).first()

        await mo.compute_is_late()
        self.assertEqual(mo.state, "In Progress")
        self.assertTrue(mo.is_late)

    async def test_a_deadline_still_ahead_is_not_late_even_if_the_start_has_passed(self):
        """A start date is a plan and can slip harmlessly; the deadline is the fact."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        await mo.update(
            scheduled_start=utc_now() - timedelta(days=2),
            date_deadline=utc_now() + timedelta(days=7),
        )
        mo = await ManufacturingOrder.filter(id=mo.id).first()

        await mo.compute_is_late()
        self.assertFalse(mo.is_late)

    async def test_with_no_deadline_a_passed_start_still_reads_late(self):
        """The fallback for an order owed to nobody — unchanged behaviour."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_mo(quantity=1.0)
        await mo.update(scheduled_start=utc_now() - timedelta(days=1))
        mo = await ManufacturingOrder.filter(id=mo.id).first()

        await mo.compute_is_late()
        self.assertIsNone(mo.date_deadline)
        self.assertTrue(mo.is_late)

    async def test_a_finished_order_is_never_late(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        await mo.update(date_deadline=utc_now() - timedelta(days=5))
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.action_start()
        await self._produce(mo, 1.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_is_late()
        self.assertEqual(mo.state, "Done")
        self.assertFalse(mo.is_late)


class TestProcurementStoresTheDemandDate(TestOnOrderManufactureProcurement):
    """The end-to-end case this field exists for: an order raised BY demand knows the
    date that demand is owed, instead of only a start date derived from it."""

    async def _delivery_due(self, wanted, qty=6):
        """A delivery that actually carries a date — the shipped helper leaves it blank,
        and a demand with no date owes nothing to keep."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.outbound_tt,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
            scheduled_date=wanted,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.finished_variant,
            quantity=qty,
        )
        await transfer.action_confirm()
        return transfer

    async def test_an_order_raised_for_a_delivery_carries_the_delivery_date(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        wanted = utc_now() + timedelta(days=12)

        await self._create_mfg_step()
        await self._delivery_due(wanted)

        mo = await ManufacturingOrder.filter(
            product_variant=self.finished_variant.id
        ).order_by("id DESC").first()
        self.assertIsNotNone(mo, "confirming the delivery should raise an order")
        self.assertIsNotNone(
            mo.date_deadline,
            "an order raised by demand must keep the date that demand is owed",
        )
        self.assertEqual(mo.date_deadline.date(), wanted.date())

    async def test_the_start_date_sits_before_the_deadline(self):
        """The two are related, not the same: production starts early enough to finish
        by the date it is owed."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        wanted = utc_now() + timedelta(days=12)

        await self._create_mfg_step()
        await self._delivery_due(wanted, qty=4)

        mo = await ManufacturingOrder.filter(
            product_variant=self.finished_variant.id
        ).order_by("id DESC").first()
        self.assertIsNotNone(mo)
        self.assertLessEqual(mo.scheduled_start, mo.date_deadline)
