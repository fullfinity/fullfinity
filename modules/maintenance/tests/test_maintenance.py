# SPDX-License-Identifier: Apache-2.0
"""Maintenance (CAFM) backend tests.

Covers: default stage on create; the equipment status state-machine driven by
corrective requests (Operational -> Under Maintenance -> Operational, and Scrapped);
meter-reading denormalisation; and the advanced-frequency preventive engine —
calendar AND meter triggers, idempotency, cursor advance, and completion-date
re-anchoring.
"""

import uuid
from datetime import date, datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.Q import Q


class MaintenanceBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()

    async def _equipment(self, **vals):
        Equipment = get_model("Equipment")
        vals.setdefault("name", f"EQ-{uuid.uuid4().hex[:6]}")
        return (await Equipment.create(**vals))[0]

    async def _request(self, equipment, **vals):
        Request = get_model("MaintenanceRequest")
        vals.setdefault("name", "Test request")
        vals["equipment"] = equipment
        return (await Request.create(**vals))[0]

    async def _reload(self, record):
        model = get_model(record.__class__.__name__)
        return await model.filter(id=record.id).first()

    async def _stage(self, is_done=False, is_scrap=False):
        Stage = get_model("MaintenanceStage")
        q = Stage.filter(is_done=is_done)
        if is_done:
            q = Stage.filter(is_done=True, is_scrap=is_scrap)
        return await q.order_by("sequence ASC").first()


class TestStageDefaults(MaintenanceBase):
    async def test_default_stage_is_first(self):
        eq = await self._equipment(name="Has stage default")
        r = await self._request(eq, name="needs a stage")
        await r.fetch_related("stage")
        self.assertIsNotNone(r.stage)
        self.assertEqual(r.stage.name, "New Request")

    async def test_collaboration_is_enabled(self):
        Equipment = get_model("Equipment")
        Request = get_model("MaintenanceRequest")
        self.assertTrue(Equipment._collaborate and Equipment._track)
        self.assertTrue(Request._collaborate and Request._track)


class TestEquipmentStateMachine(MaintenanceBase):
    async def test_corrective_open_marks_under_maintenance(self):
        eq = await self._equipment(name="Breakdown")
        self.assertEqual(eq.state, "Operational")
        await self._request(eq, maintenance_type="Corrective")
        eq = await self._reload(eq)
        self.assertEqual(eq.state, "Under Maintenance")

    async def test_repair_returns_operational(self):
        eq = await self._equipment(name="Repairable")
        r = await self._request(eq, maintenance_type="Corrective")
        eq = await self._reload(eq)
        self.assertEqual(eq.state, "Under Maintenance")
        await r.action_repair()
        eq = await self._reload(eq)
        self.assertEqual(eq.state, "Operational")
        r = await self._reload(r)
        self.assertIsNotNone(r.close_date)

    async def test_second_open_request_keeps_under_maintenance(self):
        eq = await self._equipment(name="Two breakdowns")
        r1 = await self._request(eq, name="a", maintenance_type="Corrective")
        await self._request(eq, name="b", maintenance_type="Corrective")
        await r1.action_repair()  # one closed, one still open
        eq = await self._reload(eq)
        self.assertEqual(eq.state, "Under Maintenance")

    async def test_preventive_request_does_not_change_state(self):
        eq = await self._equipment(name="Preventive only")
        await self._request(eq, maintenance_type="Preventive")
        eq = await self._reload(eq)
        self.assertEqual(eq.state, "Operational")

    async def test_scrap_retires_equipment(self):
        eq = await self._equipment(name="Scrap me")
        r = await self._request(eq, maintenance_type="Corrective")
        await r.action_scrap()
        eq = await self._reload(eq)
        self.assertEqual(eq.state, "Scrapped")

    async def test_scrapped_is_terminal(self):
        eq = await self._equipment(name="Terminal")
        r = await self._request(eq, name="scrap", maintenance_type="Corrective")
        await r.action_scrap()
        # A new corrective request must not resurrect a scrapped asset.
        await self._request(eq, name="late", maintenance_type="Corrective")
        eq = await self._reload(eq)
        self.assertEqual(eq.state, "Scrapped")


class TestScheduledEnd(MaintenanceBase):
    async def test_end_is_start_plus_duration(self):
        eq = await self._equipment(name="Scheduled")
        start = datetime(2026, 7, 10, 9, 0)
        r = await self._request(eq, scheduled_date=start, duration=3.0)
        r = await self._reload(r)
        self.assertEqual(r.scheduled_end, start + timedelta(hours=3))

    async def test_end_blank_without_duration(self):
        eq = await self._equipment(name="No duration")
        r = await self._request(eq, scheduled_date=datetime(2026, 7, 10, 9, 0), duration=0)
        r = await self._reload(r)
        self.assertIsNone(r.scheduled_end)

    async def test_end_recomputes_from_string_start(self):
        """A live form UI-effect delivers scheduled_date as an ISO string — the
        compute must coerce it rather than crash on str + timedelta."""
        eq = await self._equipment(name="String start")
        r = await self._request(eq, duration=2.0)
        r.scheduled_date = "2026-07-10T09:00:00"
        await r.compute_scheduled_end()
        self.assertEqual(r.scheduled_end, datetime(2026, 7, 10, 11, 0))

    async def test_string_start_with_zulu_suffix(self):
        eq = await self._equipment(name="Zulu start")
        r = await self._request(eq, duration=1.0)
        r.scheduled_date = "2026-07-10T09:00:00Z"
        await r.compute_scheduled_end()
        self.assertEqual(r.scheduled_end, datetime(2026, 7, 10, 10, 0))


class TestMeterReadings(MaintenanceBase):
    async def test_latest_reading_denormalises(self):
        Reading = get_model("EquipmentMeterReading")
        eq = await self._equipment(name="Metered", meter_unit="Hours")
        await Reading.create(equipment=eq, date=date.today() - timedelta(days=10), value=100.0)
        await Reading.create(equipment=eq, date=date.today(), value=250.0)
        eq = await self._reload(eq)
        self.assertEqual(eq.meter_reading, 250.0)

    async def test_delete_reverts_to_prior_reading(self):
        Reading = get_model("EquipmentMeterReading")
        eq = await self._equipment(name="Delete metered", meter_unit="Hours")
        await Reading.create(equipment=eq, date=date.today() - timedelta(days=5), value=100.0)
        latest = (await Reading.create(equipment=eq, date=date.today(), value=300.0))[0]
        await latest.delete()
        eq = await self._reload(eq)
        self.assertEqual(eq.meter_reading, 100.0)


class TestPreventiveEngine(MaintenanceBase):
    """The scheduler runs per UNIT: each line of a plan keeps its own due date / meter
    baseline, raises its own request, and is re-anchored on its own."""

    async def _plan(self, units, lines=None, **vals):
        """A plan covering `units` (equipment records); `lines` gives per-unit values in the
        same order (e.g. that unit's next_due_date / last_meter_service)."""
        Plan = get_model("MaintenancePlan")
        Line = get_model("MaintenancePlanLine")
        vals.setdefault("name", "Test plan")
        plan = (await Plan.create(**vals))[0]
        for index, unit in enumerate(units):
            line_vals = dict((lines or [{}] * len(units))[index])
            await Line.create(plan=plan.id, equipment=unit.id, **line_vals)
        return plan

    async def _line(self, plan, equipment):
        Line = get_model("MaintenancePlanLine")
        return await Line.filter(plan=plan.id, equipment=equipment.id).first()

    async def _requests_for(self, plan, equipment=None):
        Request = get_model("MaintenanceRequest")
        q = Request.filter(plan=plan, maintenance_type="Preventive")
        if equipment is not None:
            q = q.filter(equipment=equipment.id)
        return await q.all()

    async def test_calendar_due_generates_request(self):
        Plan = get_model("MaintenancePlan")
        eq = await self._equipment(name="Cal plan eq")
        plan = await self._plan(
            [eq],
            [{"next_due_date": date.today() + timedelta(days=3)}],  # inside the lead window
            trigger="Calendar",
            interval_count=3,
            interval_unit="Month",
            lead_time_days=7,
        )
        generated = await Plan.run_preventive_scheduling()
        self.assertGreaterEqual(generated, 1)
        reqs = await self._requests_for(plan)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].maintenance_type, "Preventive")
        line = await self._line(plan, eq)
        self.assertEqual(reqs[0].plan_line_id, line.id)
        # The unit's cursor advanced ~3 months out.
        self.assertGreater(line.next_due_date, date.today() + timedelta(days=30))

    async def test_calendar_not_due_generates_nothing(self):
        Plan = get_model("MaintenancePlan")
        eq = await self._equipment(name="Not due eq")
        plan = await self._plan(
            [eq],
            [{"next_due_date": date.today() + timedelta(days=60)}],  # far outside lead window
            trigger="Calendar", interval_count=1, interval_unit="Month", lead_time_days=7,
        )
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan)), 0)

    async def test_idempotent_no_duplicate_open_request(self):
        Plan = get_model("MaintenancePlan")
        eq = await self._equipment(name="Idem eq")
        plan = await self._plan(
            [eq], [{"next_due_date": date.today()}],
            trigger="Calendar", interval_count=1, interval_unit="Month", lead_time_days=7,
        )
        await Plan.run_preventive_scheduling()
        # Pull the cursor back into the window: only the open request stops a second one now.
        line = await self._line(plan, eq)
        await line.update(next_due_date=date.today())
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan)), 1)

    async def test_two_units_keep_independent_calendar_schedules(self):
        """Two units on one Calendar plan with different due dates raise requests
        independently: only the due one is serviced and advanced."""
        Plan = get_model("MaintenancePlan")
        due_unit = await self._equipment(name="Due unit")
        later_unit = await self._equipment(name="Later unit")
        later_date = date.today() + timedelta(days=40)
        plan = await self._plan(
            [due_unit, later_unit],
            [{"next_due_date": date.today() + timedelta(days=2)}, {"next_due_date": later_date}],
            trigger="Calendar", interval_count=1, interval_unit="Month", lead_time_days=7,
        )
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan, due_unit)), 1)
        self.assertEqual(len(await self._requests_for(plan, later_unit)), 0)
        self.assertEqual((await self._line(plan, later_unit)).next_due_date, later_date)
        self.assertGreater(
            (await self._line(plan, due_unit)).next_due_date, date.today() + timedelta(days=20)
        )

        # Later, the second unit comes due on its own — the first (still open) is untouched.
        await (await self._line(plan, later_unit)).update(next_due_date=date.today())
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan, due_unit)), 1)
        self.assertEqual(len(await self._requests_for(plan, later_unit)), 1)

    async def test_archived_and_scrapped_units_are_skipped(self):
        Plan = get_model("MaintenancePlan")
        live = await self._equipment(name="Live unit")
        archived = await self._equipment(name="Archived unit")
        scrapped = await self._equipment(name="Scrapped unit")
        plan = await self._plan(
            [live, archived, scrapped],
            [{"next_due_date": date.today()}] * 3,
            trigger="Calendar", interval_count=1, interval_unit="Month", lead_time_days=7,
        )
        await archived.update(active=False)
        await scrapped.update(state="Scrapped")
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan, live)), 1)
        self.assertEqual(len(await self._requests_for(plan, archived)), 0)
        self.assertEqual(len(await self._requests_for(plan, scrapped)), 0)
        # A skipped unit's schedule stays where it stood, ready if it is reinstated.
        self.assertEqual((await self._line(plan, scrapped)).next_due_date, date.today())

    async def test_inactive_plan_generates_nothing(self):
        Plan = get_model("MaintenancePlan")
        eq = await self._equipment(name="Inactive plan unit")
        plan = await self._plan(
            [eq], [{"next_due_date": date.today()}],
            trigger="Calendar", interval_count=1, interval_unit="Month", lead_time_days=7,
        )
        await plan.update(active=False)
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan)), 0)

    async def test_meter_due_generates_and_advances(self):
        Plan = get_model("MaintenancePlan")
        Reading = get_model("EquipmentMeterReading")
        eq = await self._equipment(name="Meter eq", meter_unit="Hours")
        await Reading.create(equipment=eq, date=date.today(), value=600.0)
        plan = await self._plan([eq], [{"last_meter_service": 0.0}], trigger="Meter", meter_interval=500.0)
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan)), 1)
        self.assertEqual((await self._line(plan, eq)).last_meter_service, 600.0)

    async def test_switching_to_meter_measures_from_the_current_reading(self):
        """A unit with no service yet is measured from where its meter stands, not from 0.

        Its baseline used to read 0.0 whether or not anyone had set it, so "blank" could not
        be told apart and a unit already at 5,000 hours fell due the moment its plan switched
        to Meter."""
        Plan = get_model("MaintenancePlan")
        Reading = get_model("EquipmentMeterReading")
        eq = await self._equipment(name="Switched unit", meter_unit="Hours")
        await Reading.create(equipment=eq, date=date.today(), value=5000.0)
        plan = await self._plan(
            [eq], [{"next_due_date": date.today() + timedelta(days=90)}],
            trigger="Calendar", interval_count=1, interval_unit="Month",
        )
        self.assertIsNone((await self._line(plan, eq)).last_meter_service)
        await plan.update(trigger="Meter", meter_interval=500.0)
        self.assertEqual((await self._line(plan, eq)).last_meter_service, 5000.0)
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan)), 0)

    async def test_meter_not_due_generates_nothing(self):
        Plan = get_model("MaintenancePlan")
        Reading = get_model("EquipmentMeterReading")
        eq = await self._equipment(name="Meter under eq", meter_unit="Hours")
        await Reading.create(equipment=eq, date=date.today(), value=100.0)
        plan = await self._plan([eq], [{"last_meter_service": 0.0}], trigger="Meter", meter_interval=500.0)
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan)), 0)

    async def test_meter_units_measured_against_their_own_baseline(self):
        """Same meter reading, different baselines: only the unit that has run a full
        interval since ITS last service is due."""
        Plan = get_model("MaintenancePlan")
        Reading = get_model("EquipmentMeterReading")
        worn = await self._equipment(name="Worn lift", meter_unit="Hours")
        fresh = await self._equipment(name="Fresh lift", meter_unit="Hours")
        await Reading.create(equipment=worn, date=date.today(), value=1000.0)
        await Reading.create(equipment=fresh, date=date.today(), value=1000.0)
        plan = await self._plan(
            [worn, fresh],
            [{"last_meter_service": 700.0}, {"last_meter_service": 900.0}],
            trigger="Meter", meter_interval=250.0,
        )
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan, worn)), 1)
        self.assertEqual(len(await self._requests_for(plan, fresh)), 0)
        self.assertEqual((await self._line(plan, worn)).last_meter_service, 1000.0)
        self.assertEqual((await self._line(plan, fresh)).last_meter_service, 900.0)

    async def test_meter_unit_shows_the_reading_it_falls_due_at(self):
        """A Meter unit has no due date, so its line says WHEN in meter terms: baseline plus
        interval, beside the unit's current reading — per unit, read for a whole page at once.
        A Calendar unit has no such reading."""
        Reading = get_model("EquipmentMeterReading")
        worn = await self._equipment(name="Due-at worn", meter_unit="Hours")
        fresh = await self._equipment(name="Due-at fresh", meter_unit="Hours")
        await Reading.create(equipment=worn, date=date.today(), value=1000.0)
        await Reading.create(equipment=fresh, date=date.today(), value=950.0)
        plan = await self._plan(
            [worn, fresh],
            [{"last_meter_service": 700.0}, {"last_meter_service": 900.0}],
            trigger="Meter", meter_interval=250.0,
        )
        lines = await get_model("MaintenancePlanLine").filter(plan=plan.id).order_by("id ASC").all()
        self.assertEqual([line.meter_due_at for line in lines], [950.0, 1150.0])
        self.assertEqual([line.current_meter for line in lines], [1000.0, 950.0])

        cal_unit = await self._equipment(name="Due-at calendar")
        cal_plan = await self._plan([cal_unit], trigger="Calendar", interval_count=1, interval_unit="Month")
        self.assertIsNone((await self._line(cal_plan, cal_unit)).meter_due_at)

    async def test_meter_due_at_is_the_threshold_the_sweep_uses(self):
        """The reading shown is exactly the one that raises the request: at it, due; just
        below it, not."""
        Plan = get_model("MaintenancePlan")
        Reading = get_model("EquipmentMeterReading")
        at = await self._equipment(name="At threshold", meter_unit="Hours")
        below = await self._equipment(name="Below threshold", meter_unit="Hours")
        await Reading.create(equipment=at, date=date.today(), value=750.0)
        await Reading.create(equipment=below, date=date.today(), value=749.0)
        plan = await self._plan(
            [at, below],
            [{"last_meter_service": 500.0}, {"last_meter_service": 500.0}],
            trigger="Meter", meter_interval=250.0,
        )
        self.assertEqual((await self._line(plan, at)).meter_due_at, 750.0)
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan, at)), 1)
        self.assertEqual(len(await self._requests_for(plan, below)), 0)

    async def test_meter_baseline_defaults_to_current_reading(self):
        """A unit added to a Meter plan without a baseline starts from its current meter —
        it is not serviced at once for the hours it ran before it was on the plan."""
        Plan = get_model("MaintenancePlan")
        Reading = get_model("EquipmentMeterReading")
        eq = await self._equipment(name="Seasoned lift", meter_unit="Hours")
        await Reading.create(equipment=eq, date=date.today(), value=4000.0)
        plan = await self._plan([eq], trigger="Meter", meter_interval=250.0)
        line = await self._line(plan, eq)
        self.assertEqual(line.last_meter_service, 4000.0)
        self.assertIsNone(line.next_due_date)
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan)), 0)

    async def test_calendar_due_date_defaults_one_interval_out(self):
        eq = await self._equipment(name="New calendar unit")
        plan = await self._plan([eq], trigger="Calendar", interval_count=2, interval_unit="Week")
        line = await self._line(plan, eq)
        self.assertEqual(line.next_due_date, date.today() + timedelta(weeks=2))

    async def test_picking_equipment_fills_the_unit_schedule(self):
        """The grid / catalog path: picking a unit starts its schedule through the line's own
        derivation (`compute_schedule_start`), exactly as a create does."""
        Line = get_model("MaintenancePlanLine")
        Reading = get_model("EquipmentMeterReading")
        eq = await self._equipment(name="Picked lift", meter_unit="Hours")
        await Reading.create(equipment=eq, date=date.today(), value=320.0)
        meter_plan = await self._plan([], trigger="Meter", meter_interval=250.0, name="Picked meter")
        line = await Line.new({"plan": meter_plan.id, "equipment": eq.id}, False)
        line, changed = await line.trigger_ui_effects("equipment")
        self.assertEqual(line.last_meter_service, 320.0)
        self.assertIsNone(line.next_due_date)
        self.assertIn("last_meter_service", changed)

        cal_plan = await self._plan([], trigger="Calendar", interval_count=3, interval_unit="Month", name="Picked cal")
        line = await Line.new({"plan": cal_plan.id, "equipment": eq.id}, False)
        line, changed = await line.trigger_ui_effects("equipment")
        self.assertGreater(line.next_due_date, date.today() + timedelta(days=80))
        self.assertIn("next_due_date", changed)

    async def test_a_given_schedule_stands_until_the_unit_changes(self):
        """A staggered due date typed for one unit survives other writes; moving the line to
        another unit starts that unit's schedule afresh."""
        Line = get_model("MaintenancePlanLine")
        eq = await self._equipment(name="Staggered unit")
        other = await self._equipment(name="Replacement unit")
        staggered = date.today() + timedelta(days=11)
        plan = await self._plan(
            [eq], [{"next_due_date": staggered}],
            trigger="Calendar", interval_count=1, interval_unit="Month", name="Staggered",
        )
        line = await self._line(plan, eq)
        self.assertEqual(line.next_due_date, staggered)

        await line.update(equipment=other.id)
        line = await Line.filter(id=line.id).first()
        self.assertGreater(line.next_due_date, date.today() + timedelta(days=27))

    async def test_switching_trigger_fills_blank_unit_schedules(self):
        eq = await self._equipment(name="Switching unit", meter_unit="Hours")
        plan = await self._plan([eq], trigger="Meter", meter_interval=100.0)
        self.assertIsNone((await self._line(plan, eq)).next_due_date)
        await plan.update(trigger="Calendar", interval_count=1, interval_unit="Month")
        self.assertIsNotNone((await self._line(plan, eq)).next_due_date)

    async def test_completion_date_reanchors_only_that_unit(self):
        Plan = get_model("MaintenancePlan")
        first = await self._equipment(name="Completion eq A")
        second = await self._equipment(name="Completion eq B")
        plan = await self._plan(
            [first, second],
            [{"next_due_date": date.today()}, {"next_due_date": date.today() + timedelta(days=1)}],
            trigger="Calendar", interval_count=1, interval_unit="Month",
            lead_time_days=7, repeat_from="Completion Date",
        )
        await Plan.run_preventive_scheduling()
        self.assertEqual(len(await self._requests_for(plan)), 2)
        second_before = (await self._line(plan, second)).next_due_date

        # Pull A's cursor back so the re-anchor is visible, then close A's request today.
        await (await self._line(plan, first)).update(next_due_date=date.today() - timedelta(days=90))
        (req_a,) = await self._requests_for(plan, first)
        await req_a.action_repair()

        expected = date.today() + timedelta(days=27)
        self.assertGreaterEqual((await self._line(plan, first)).next_due_date, expected)
        self.assertEqual((await self._line(plan, second)).next_due_date, second_before)

    async def test_one_line_per_unit_per_plan(self):
        Line = get_model("MaintenancePlanLine")
        eq = await self._equipment(name="Unique unit")
        other = await self._equipment(name="Other unit")
        plan = await self._plan([eq], trigger="Calendar")
        with self.assertRaises(ValidationError):
            await Line.create(plan=plan.id, equipment=eq.id)
        # …nor twice in one batch
        plan2 = await self._plan([], trigger="Calendar", name="Batch plan")
        with self.assertRaises(ValidationError):
            await Line.create([
                {"plan": plan2.id, "equipment": other.id},
                {"plan": plan2.id, "equipment": other.id},
            ])
        # …nor by moving an existing line onto a unit already on the plan
        moved = (await Line.create(plan=plan.id, equipment=other.id))[0]
        with self.assertRaises(ValidationError):
            await moved.update(equipment=eq.id)
        # The same unit on a DIFFERENT plan is fine.
        await Line.create(plan=plan2.id, equipment=eq.id)
        self.assertEqual(await Line.filter(equipment=eq.id).count(), 2)

    async def test_unique_constraint_is_declared(self):
        self.assertIn(("plan", "equipment"), [tuple(c) for c in get_model("MaintenancePlanLine")._unique_together])

    async def test_request_plan_follows_its_line(self):
        Request = get_model("MaintenanceRequest")
        eq = await self._equipment(name="Linked unit")
        plan = await self._plan([eq], trigger="Calendar")
        other_plan = await self._plan([], trigger="Calendar", name="Unrelated plan")
        line = await self._line(plan, eq)
        req = (await Request.create(name="x", equipment=eq.id, maintenance_type="Preventive", plan_line=line.id))[0]
        self.assertEqual(req.plan_id, plan.id)
        with self.assertRaises(ValidationError):
            await Request.create(
                name="y", equipment=eq.id, maintenance_type="Preventive", plan_line=line.id, plan=other_plan.id
            )

    async def test_duplicate_plan_copies_its_units(self):
        eq = await self._equipment(name="Cloned unit")
        plan = await self._plan([eq], [{"next_due_date": date(2031, 5, 1)}], trigger="Calendar")
        copy = await plan.clone()
        self.assertNotEqual(copy.id, plan.id)
        line = await self._line(copy, eq)
        self.assertIsNotNone(line)
        self.assertEqual(line.next_due_date, date(2031, 5, 1))

    async def test_equipment_next_preventive_reads_its_calendar_schedules(self):
        eq = await self._equipment(name="Next preventive unit")
        await self._plan([eq], [{"next_due_date": date(2031, 6, 1)}], trigger="Calendar", name="Later")
        await self._plan([eq], [{"next_due_date": date(2031, 2, 1)}], trigger="Calendar", name="Sooner")
        await self._plan([eq], trigger="Meter", meter_interval=100.0, name="Metered")
        inactive = await self._plan([eq], [{"next_due_date": date(2030, 1, 1)}], trigger="Calendar", name="Off")
        await inactive.update(active=False)
        eq = await self._reload(eq)
        self.assertEqual(eq.next_preventive_date, date(2031, 2, 1))

    async def test_plan_list_counts_units_and_earliest_due(self):
        Plan = get_model("MaintenancePlan")
        a = await self._equipment(name="Count A")
        b = await self._equipment(name="Count B")
        plan = await self._plan(
            [a, b],
            [{"next_due_date": date(2031, 9, 1)}, {"next_due_date": date(2031, 4, 1)}],
            trigger="Calendar",
        )
        plan = await Plan.filter(id=plan.id).first()
        self.assertEqual(plan.unit_count, 2)
        self.assertEqual(plan.earliest_due_date, date(2031, 4, 1))

    async def test_plan_search_finds_it_by_equipment(self):
        Plan = get_model("MaintenancePlan")
        eq = await self._equipment(name=f"Searchable Grinder {uuid.uuid4().hex[:4]}")
        other = await self._equipment(name="Searchable sibling")
        plan = await self._plan([eq, other], trigger="Calendar", name="Unrelated routine name")
        ids = [r.id for r in await Plan.name_search(term=eq.name, limit=50)]
        self.assertIn(plan.id, ids)
        self.assertEqual(ids.count(plan.id), 1)


class TestOverviewPreventive(MaintenanceBase):
    async def test_overdue_counts_units_and_upcoming_lists_them(self):
        Plan = get_model("MaintenancePlan")
        Line = get_model("MaintenancePlanLine")
        Overview = get_model("MaintenanceOverview")
        team = (await get_model("MaintenanceTeam").create(name=f"Overview team {uuid.uuid4().hex[:4]}"))[0]
        late_a = await self._equipment(name="Late A")
        late_b = await self._equipment(name="Late B")
        soon = await self._equipment(name="Soon C")
        scrapped = await self._equipment(name="Scrapped D")
        plan = (await Plan.create(name="Overview plan", trigger="Calendar", team=team.id))[0]
        for unit, due in (
            (late_a, date.today() - timedelta(days=5)),
            (late_b, date.today() - timedelta(days=1)),
            (soon, date.today() + timedelta(days=4)),
            (scrapped, date.today() - timedelta(days=9)),
        ):
            await Line.create(plan=plan.id, equipment=unit.id, next_due_date=due)
        await scrapped.update(state="Scrapped")

        metrics = await Overview._compute(self.env, team_id=team.id, company_ids=None)
        # Two late UNITS on one plan count twice; the scrapped unit is never "overdue".
        self.assertEqual(metrics["overdue_preventive"], 2)
        upcoming = metrics["upcoming_preventive"]
        self.assertEqual([row["equipment"] for row in upcoming], ["Late A", "Late B", "Soon C"])
        self.assertTrue(all(row["plan"] == "Overview plan" for row in upcoming))
        self.assertEqual(len({row["id"] for row in upcoming}), 3)  # one row per unit

        # A row opens the plan it belongs to.
        overview = await Overview.new({})
        action = await overview.action_open_plan(item_id=upcoming[0]["id"])
        self.assertEqual(action["record_id"], plan.id)
        self.assertEqual(action["model"], "MaintenancePlan")

    async def test_requests_are_counted_for_the_period_and_the_one_before(self):
        from fullfinity.engine.base import company_today
        from fullfinity.engine.periods import period as reporting_period
        from fullfinity.engine.q_expression_utils import eval_q

        Overview = get_model("MaintenanceOverview")
        team = (await get_model("MaintenanceTeam").create(name=f"Period team {uuid.uuid4().hex[:4]}"))[0]
        unit = await self._equipment(name="Period unit", team=team.id)
        today = await company_today()
        window = await reporting_period("Last 30 Days")
        await self._request(unit.id, team=team.id, request_date=today)
        await self._request(unit.id, team=team.id, request_date=today - timedelta(days=2))
        await self._request(unit.id, team=team.id, request_date=window.before.start)
        await self._request(unit.id, team=team.id, request_date=window.before.start - timedelta(days=1))

        metrics = await Overview._compute(self.env, team_id=team.id, company_ids=None, period="Last 30 Days")
        self.assertEqual((metrics["requests"], metrics["requests_before"]), (2, 1))

        # The card opens exactly the requests it counted.
        overview = await Overview.new({"team": team.id, "period": "Last 30 Days"})
        action = await overview.action_view_requests()
        opened = await get_model("MaintenanceRequest").filter(eval_q(action["global_filter"])).all()
        self.assertEqual(len(opened), 2)


class TestPlanViewsFetchWithData(MaintenanceBase):
    """The plan / plan-line / equipment views must fetch with real rows behind them, so their
    calculated columns (unit count, earliest due, last request, trigger, next preventive)
    actually run against the composed field list — the generic sweep reads an empty table."""

    async def test_views_fetch_their_composed_fields(self):
        from fullfinity.engine.action_builder import process_views, resolve_inheritance

        Plan = get_model("MaintenancePlan")
        Line = get_model("MaintenancePlanLine")
        eq = await self._equipment(name="Fetched unit")
        plan = (await Plan.create(name="Fetched plan", trigger="Calendar"))[0]
        line = (await Line.create(plan=plan.id, equipment=eq.id, next_due_date=date.today()))[0]
        await Plan.run_preventive_scheduling()

        UiView = get_model("UiView")
        identifiers = [
            "maintenance_plan_list_view",
            "maintenance_plan_form_view",
            "maintenance_plan_line_list_view",
            "equipment_plan_line_list_view",
            "equipment_form_view",
            "equipment_kanban_view",
        ]
        for identifier in identifiers:
            view = await UiView.filter(identifier=identifier).first()
            self.assertIsNotNone(view, identifier)
            resolved = await resolve_inheritance(view)
            _arch, fields = await process_views(resolved.arch, view_model=view.model, view_type=view.type)
            model = get_model(view.model)
            record_id = {"MaintenancePlan": plan.id, "MaintenancePlanLine": line.id, "Equipment": eq.id}[view.model]
            record = await model.filter(id=record_id).with_fields(*fields, "id", "display_name").first()
            self.assertIsNotNone(record, identifier)

        fetched = await Line.filter(id=line.id).first()
        self.assertIsNotNone(fetched.last_request)
        self.assertEqual(fetched.trigger, "Calendar")


class TestPreventiveFailureIsVisible(MaintenanceBase):
    """A unit whose preventive service failed to schedule was logged and skipped — every day,
    with nothing on the equipment. Its half-done work (a request raised, then a failure) also
    stayed behind with no savepoint. Now the unit's work is rolled back whole, and the
    equipment carries one note per distinct reason."""

    # The engine tests' fixtures, borrowed rather than inherited (inheriting re-runs them all).
    _plan = TestPreventiveEngine._plan
    _requests_for = TestPreventiveEngine._requests_for

    async def test_a_failed_unit_leaves_no_request_and_a_single_note(self):
        from unittest.mock import patch

        Plan = get_model("MaintenancePlan")
        eq = await self._equipment(name="Failing schedule eq")
        plan = await self._plan(
            [eq],
            [{"next_due_date": date.today() + timedelta(days=1)}],
            trigger="Calendar", interval_count=1, interval_unit="Month", lead_time_days=7,
        )

        async def advance_breaks(line, today, meter_value):
            raise RuntimeError("interval unit is not configured")

        target = "fullfinity.modules.maintenance.models.maintenance_plan.advance_schedule"
        with patch(target, advance_breaks):
            await Plan.run_preventive_scheduling()
            await Plan.run_preventive_scheduling()  # the next day: same cause

        self.assertEqual(await self._requests_for(plan), [],
                         "the request raised before the failure was left behind")
        notes = await get_model("Message").filter(
            model="Equipment", document=eq.id, message_type="Note").all()
        relevant = [n for n in notes if "could not be scheduled" in (n.content or "")]
        self.assertEqual(len(relevant), 1, "one note per distinct reason, not one per run")
        self.assertIn("interval unit is not configured", relevant[0].content)


class TestAssignmentDefaults(MaintenanceBase):
    """The equipment's Maintenance Team / Default Technician and the Default Team setting
    reach a new request. All three were shown and editable, and read by nothing — a
    breakdown on a machine with a named crew was raised to no team and no technician."""

    async def _team(self, name, **vals):
        return (await get_model("MaintenanceTeam").create(name=name, **vals))[0]

    async def test_request_takes_the_equipments_team_and_technician(self):
        team = await self._team("Line crew")
        eq = await self._equipment(team=team, technician=self.admin)
        r = await self._request(eq, name="Spindle noise")
        self.assertEqual(r.team_id, team.id)
        self.assertEqual(r.technician_id, self.admin.id)

    async def test_a_given_team_and_technician_stand(self):
        line_crew = await self._team("Line crew 2")
        other = await self._team("Night shift")
        eq = await self._equipment(team=line_crew)
        r = await self._request(eq, name="Given team", team=other)
        self.assertEqual(r.team_id, other.id)

    async def test_default_team_setting_applies_when_equipment_names_none(self):
        from fullfinity.engine.middleware import set_param

        default = await self._team("Default crew")
        eq = await self._equipment(name="No team")
        await eq.update(team=None)
        await set_param("maintenance_default_team", str(default.id))
        r = await self._request(eq, name="Falls back")
        self.assertEqual(r.team_id, default.id)

    async def test_default_team_resolves_to_the_shipped_team(self):
        shipped = await get_model("MaintenanceTeam").filter(identifier="maintenance_team_default").first()
        if not shipped:
            self.skipTest("shipped Maintenance team not loaded")
        Configuration = get_model("Configuration")
        self.assertEqual(await Configuration.get_config("maintenance_default_team"), shipped.id)

    async def test_new_plan_takes_the_lead_time_setting(self):
        from fullfinity.engine.middleware import set_param

        await set_param("maintenance_preventive_lead_days", "12")
        plan = (await get_model("MaintenancePlan").create(name="Lead time from setting"))[0]
        self.assertEqual(plan.lead_time_days, 12)
