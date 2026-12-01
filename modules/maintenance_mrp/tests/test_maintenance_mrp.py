# SPDX-License-Identifier: Apache-2.0
"""maintenance_mrp bridge tests.

Covers: the Equipment -> WorkCenter link; the derived `under_maintenance` /
`open_maintenance_count` flags; the WorkOrder start block while the machine is under
a breakdown (and its release once repaired); and the Report-Breakdown flow that
raises a corrective request from the shop floor.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class MaintenanceMrpBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()

        Currency = get_model("Currency")
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")

        cls.currency = await Currency.filter(name="USD").first()
        if not cls.currency:
            cls.currency = (await Currency.create(name="USD", symbol="$", rounding=0.01))[0]
        cls.company = (await Company.create(name=f"MNT-{uuid.uuid4().hex[:6]}", currency=cls.currency))[0]
        cls.warehouse = (await Warehouse.create(name="MNT WH", code=f"M{uuid.uuid4().hex[:4]}", company=cls.company))[0]
        cls.product = (await Product.create(name="Widget", company=cls.company))[0]
        cls.variant = await ProductVariant.filter(product=cls.product, active=True).first()
        cls.bom = (await Bom.create(product=cls.product, quantity=1.0))[0]

    async def _work_center(self, name="WC"):
        WorkCenter = get_model("WorkCenter")
        return (
            await WorkCenter.create(
                name=f"{name}-{uuid.uuid4().hex[:5]}",
                capacity=1.0,
                cost_per_hour=40.0,
                time_efficiency=100.0,
                company=self.company,
                currency=self.currency,
            )
        )[0]

    async def _equipment(self, work_center=None, **vals):
        Equipment = get_model("Equipment")
        vals.setdefault("name", f"EQ-{uuid.uuid4().hex[:5]}")
        # Scope to this test's company, like every other fixture here — else Equipment
        # defaults to the acting user's company and crosses the (same-company) work center.
        vals.setdefault("company", self.company.id)
        if work_center is not None:
            vals["work_center"] = work_center
        return (await Equipment.create(**vals))[0]

    async def _work_order(self, work_center, name="Op"):
        MO = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = (
            await MO.create(
                product_variant=self.variant,
                bom=self.bom,
                quantity=1.0,
                warehouse=self.warehouse,
                currency=self.currency,
            )
        )[0]
        return (
            await WorkOrder.create(
                manufacturing_order=mo,
                work_center=work_center,
                name=name,
            )
        )[0]

    async def _corrective(self, equipment, **vals):
        Request = get_model("MaintenanceRequest")
        vals.setdefault("name", "Breakdown")
        vals["equipment"] = equipment
        vals["maintenance_type"] = "Corrective"
        return (await Request.create(**vals))[0]

    async def _reload(self, record):
        return await get_model(record.__class__.__name__).filter(id=record.id).first()


class TestEquipmentWorkCenterLink(MaintenanceMrpBase):
    async def test_equipment_links_to_work_center(self):
        wc = await self._work_center()
        eq = await self._equipment(work_center=wc)
        eq = await self._reload(eq)
        self.assertEqual(eq.work_center_id, wc.id)

    async def test_under_maintenance_flags(self):
        WorkCenter = get_model("WorkCenter")
        wc = await self._work_center()
        eq = await self._equipment(work_center=wc)

        wc = await WorkCenter.filter(id=wc.id).first()
        self.assertFalse(wc.under_maintenance)
        self.assertEqual(wc.open_maintenance_count, 0)

        req = await self._corrective(eq)
        wc = await WorkCenter.filter(id=wc.id).first()
        self.assertTrue(wc.under_maintenance)
        self.assertEqual(wc.open_maintenance_count, 1)

        await req.action_repair()
        wc = await WorkCenter.filter(id=wc.id).first()
        self.assertFalse(wc.under_maintenance)
        self.assertEqual(wc.open_maintenance_count, 0)


class TestWorkOrderBlocking(MaintenanceMrpBase):
    async def test_start_blocked_under_breakdown(self):
        wc = await self._work_center()
        eq = await self._equipment(work_center=wc)
        wo = await self._work_order(wc)
        await self._corrective(eq)

        with self.assertRaises(UserError):
            await wo.action_start()

    async def test_start_allowed_after_repair(self):
        wc = await self._work_center()
        eq = await self._equipment(work_center=wc)
        wo = await self._work_order(wc)
        req = await self._corrective(eq)
        await req.action_repair()

        # No breakdown open now — start should proceed.
        await wo.action_start()
        wo = await self._reload(wo)
        self.assertEqual(wo.state, "In Progress")

    async def test_start_unaffected_without_equipment(self):
        wc = await self._work_center()  # no equipment linked
        wo = await self._work_order(wc)
        await wo.action_start()
        wo = await self._reload(wo)
        self.assertEqual(wo.state, "In Progress")


class TestReportBreakdown(MaintenanceMrpBase):
    async def test_report_breakdown_creates_request(self):
        Request = get_model("MaintenanceRequest")
        wc = await self._work_center()
        eq = await self._equipment(work_center=wc)
        wo = await self._work_order(wc)

        await wo.action_report_breakdown()

        reqs = await Request.filter(equipment=eq, maintenance_type="Corrective").all()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].priority, "High")
        # The new breakdown flips the equipment to Under Maintenance.
        eq = await self._reload(eq)
        self.assertEqual(eq.state, "Under Maintenance")

    async def test_report_breakdown_without_equipment_errors(self):
        wc = await self._work_center()
        wo = await self._work_order(wc)
        with self.assertRaises(UserError):
            await wo.action_report_breakdown()
