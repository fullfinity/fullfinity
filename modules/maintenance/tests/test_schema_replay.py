# SPDX-License-Identifier: Apache-2.0
"""Fixtures for the maintenance schema ledger's `data`/`complex` entries."""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.maintenance.migrations import split_plans_into_units


class SplitPlansIntoUnitsTest(TestCase):
    """`data` id=1: every single-equipment plan becomes a plan with ONE line carrying that
    unit and its schedule unchanged; the requests it raised point at the line.

    Rebuilds the pre-split shape — the plan's own `equipment_id` / `next_due_date` /
    `last_meter_service` columns, which ledger ids 2-4 drop after this hook — seeds legacy
    plans in it, runs the hook, and checks the carry, the request link and the no-op re-run.
    """

    async def _legacy_columns(self):
        await self.execute_ddl("ALTER TABLE maintenanceplan ADD COLUMN IF NOT EXISTS equipment_id integer")
        await self.execute_ddl("ALTER TABLE maintenanceplan ADD COLUMN IF NOT EXISTS next_due_date date")
        await self.execute_ddl(
            "ALTER TABLE maintenanceplan ADD COLUMN IF NOT EXISTS last_meter_service double precision"
        )

    async def _drop_legacy_columns(self):
        for column in ("equipment_id", "next_due_date", "last_meter_service"):
            await self.execute_ddl(f"ALTER TABLE maintenanceplan DROP COLUMN IF EXISTS {column}")

    async def test_each_plan_gets_its_unit_and_schedule(self):
        Equipment = get_model("Equipment")
        Plan = get_model("MaintenancePlan")
        Line = get_model("MaintenancePlanLine")
        Request = get_model("MaintenanceRequest")
        conn = self.env.conn

        cnc = (await Equipment.create(name=f"Legacy CNC {uuid.uuid4().hex[:6]}"))[0]
        van = (await Equipment.create(name=f"Legacy Van {uuid.uuid4().hex[:6]}"))[0]
        calendar = (await Plan.create(name="Legacy lubrication", trigger="Calendar", identifier="legacy_plan_lube"))[0]
        meter = (await Plan.create(name="Legacy oil change", trigger="Meter", meter_interval=10000.0))[0]
        request = (await Request.create(
            name="Legacy lubrication", equipment=cnc.id, maintenance_type="Preventive", plan=calendar.id,
        ))[0]

        await self._legacy_columns()
        try:
            await conn.execute(
                "UPDATE maintenanceplan SET equipment_id = $1, next_due_date = $2, last_meter_service = 0 "
                "WHERE id = $3",
                cnc.id, date(2031, 3, 14), calendar.id,
            )
            await conn.execute(
                "UPDATE maintenanceplan SET equipment_id = $1, next_due_date = $2, last_meter_service = $3 "
                "WHERE id = $4",
                van.id, date(2020, 1, 1), 54000.0, meter.id,
            )

            await split_plans_into_units(self.env)

            lines = await Line.filter(plan__id__in=[calendar.id, meter.id]).all()
            self.assertEqual(len(lines), 2)
            by_plan = {line.plan_id: line for line in lines}

            cal_line = by_plan[calendar.id]
            self.assertEqual(cal_line.equipment_id, cnc.id)
            self.assertEqual(cal_line.next_due_date, date(2031, 3, 14))  # not shifted
            self.assertEqual(cal_line.company_id, calendar.company_id)
            self.assertEqual(cal_line.identifier, "legacy_plan_lube_line")

            meter_line = by_plan[meter.id]
            self.assertEqual(meter_line.equipment_id, van.id)
            self.assertEqual(meter_line.last_meter_service, 54000.0)  # baseline kept
            self.assertIsNone(meter_line.next_due_date)  # a Meter unit has no due date
            # A plan made in the app has a generated identifier; its line gets its own.
            self.assertTrue(meter_line.identifier.startswith("MaintenancePlanLine_"))

            request = await Request.filter(id=request.id).first()
            self.assertEqual(request.plan_line_id, cal_line.id)
            self.assertEqual(request.plan_id, calendar.id)

            # Idempotent: a second run adds nothing and keeps the link.
            await split_plans_into_units(self.env)
            self.assertEqual(await Line.filter(plan__id__in=[calendar.id, meter.id]).count(), 2)
        finally:
            await self._drop_legacy_columns()

    async def test_noop_without_the_old_columns(self):
        """A database created after the split has no `maintenanceplan.equipment_id`."""
        Line = get_model("MaintenancePlanLine")
        before = await Line.filter().count()
        await split_plans_into_units(self.env)
        self.assertEqual(await Line.filter().count(), before)
