# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
mrp_aps tests — the scenario solve (global load leveling), apply, and guards.

The key behavior over the base greedy scheduler: two MOs sharing one work center
are sequenced without overlap (the base scheduler can double-book across MOs).

Run with:
    ./fullfinity-server -c config.yaml -db fullfinity test --module mrp_aps
"""

from datetime import datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError


class TestMrpAps(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")
        WorkCenter = get_model("WorkCenter")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.MO = get_model("ManufacturingOrder")
        self.WorkOrder = get_model("WorkOrder")
        self.Scenario = get_model("SchedulingScenario")

        # Isolate from demo data: action_solve() schedules EVERY confirmed MO, so move any
        # pre-existing (demo) confirmed MOs out of scope — these tests assert only about the
        # MOs they create.
        demo_mos = await self.MO.filter(state="Confirmed").all()
        if demo_mos:
            await self.MO.update(demo_mos, state="Draft")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)
        self.company = await Company.create(name="APS Co", currency=self.currency)
        self.warehouse = await Warehouse.create(name="APS WH", code="APS-WH", company=self.company)

        self.finished = await Product.create(name="APS Finished", track_inventory=True, company=self.company)
        self.finished_v = await ProductVariant.filter(product=self.finished, active=True).first()
        self.component = await Product.create(name="APS Component", track_inventory=True, company=self.company)
        self.component_v = await ProductVariant.filter(product=self.component, active=True).first()

        # One shared work center — the contended resource APS must level.
        self.work_center = await WorkCenter.create(
            name="APS Station", capacity=1.0, cost_per_hour=50.0, time_efficiency=100.0,
            hours_per_day=8.0, company=self.company, currency=self.currency,
        )

        self.bom = (await Bom.create(product=self.finished, quantity=1.0))[0]
        await BomLine.create(bom=self.bom, component_variant=self.component_v, quantity=1.0, sequence=10)
        await BomOperation.create(
            bom=self.bom, name="Assemble", sequence=10, work_center=self.work_center,
            setup_time=0.0, duration_per_unit=60.0, cleanup_time=0.0,
        )

    async def _confirm_mo(self, qty=1.0, priority=0):
        mo = await self.MO.create(
            product_variant=self.finished_v, bom=self.bom, quantity=qty,
            warehouse=self.warehouse, currency=self.currency, priority=priority,
        )
        await mo.action_confirm()
        return mo

    async def test_solve_levels_shared_work_center(self):
        await self._confirm_mo()
        await self._confirm_mo()

        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        await scenario.action_solve()

        scenario = await self.Scenario.filter(id=scenario.id).first()
        self.assertEqual(scenario.state, "Solved")
        self.assertEqual(scenario.scheduled_count, 2)
        # Either backend is valid — CP-SAT when OR-Tools is installed, Heuristic otherwise.
        # The leveling behaviour is asserted by scheduled_count and the ordering below.
        self.assertIn(scenario.solver_used, ("Heuristic", "CP-SAT"))

        Line = get_model("SchedulingScenarioLine")
        lines = await Line.filter(scenario=scenario.id).order_by("proposed_start ASC").all()
        self.assertEqual(len(lines), 2)
        # Same work center → the two proposed intervals must not overlap.
        self.assertLessEqual(lines[0].proposed_end, lines[1].proposed_start)

    async def test_apply_writes_work_orders(self):
        await self._confirm_mo()
        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        await scenario.action_solve()
        await scenario.action_apply_schedule()

        scenario = await self.Scenario.filter(id=scenario.id).first()
        self.assertEqual(scenario.state, "Applied")

        Line = get_model("SchedulingScenarioLine")
        line = await Line.filter(scenario=scenario.id).first()
        wo = await self.WorkOrder.filter(id=line.work_order_id).first()
        self.assertEqual(wo.scheduled_start, line.proposed_start)
        self.assertEqual(wo.scheduled_end, line.proposed_end)

    async def test_apply_requires_solved(self):
        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        with self.assertRaises(UserError):
            await scenario.action_apply_schedule()

    async def test_solve_with_no_confirmed_mos(self):
        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        await scenario.action_solve()
        scenario = await self.Scenario.filter(id=scenario.id).first()
        self.assertEqual(scenario.state, "Solved")
        self.assertEqual(scenario.scheduled_count, 0)

    async def test_shift_label_is_human_readable(self):
        # Raw shift minutes are unreadable in the proposal table; the computed
        # shift_state/shift_label turn them into a badge + plain-language magnitude.
        Line = get_model("SchedulingScenarioLine")
        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        now = datetime(2026, 6, 24, 9, 0, 0)

        # No current schedule -> newly scheduled.
        new_line = (await Line.create(scenario=scenario.id, current_start=None, shift_minutes=None))[0]
        self.assertEqual(new_line.shift_state, "New")

        unchanged = (await Line.create(scenario=scenario.id, current_start=now, shift_minutes=0.0))[0]
        self.assertEqual(unchanged.shift_state, "Unchanged")

        later = (await Line.create(scenario=scenario.id, current_start=now, shift_minutes=1500.0))[0]  # 1d 1h
        self.assertEqual(later.shift_state, "Later")
        self.assertEqual(later.shift_label, "1d 1h later")

        earlier = (await Line.create(scenario=scenario.id, current_start=now, shift_minutes=-120.0))[0]  # 2h
        self.assertEqual(earlier.shift_state, "Earlier")
        self.assertEqual(earlier.shift_label, "2h earlier")

    async def test_summary_labels_humanized(self):
        # Raw makespan hours / lateness minutes are unreadable on the form.
        s = (await self.Scenario.create(name="S", reference="Test"))[0]
        await s.update(makespan_hours=51.66, total_lateness=0.0)
        s = await self.Scenario.filter(id=s.id).first()
        self.assertEqual(s.makespan_label, "2d 3h")
        self.assertEqual(s.lateness_label, "On time")

        await s.update(total_lateness=150.0)  # 2h 30m
        s = await self.Scenario.filter(id=s.id).first()
        self.assertEqual(s.lateness_label, "2h 30m late")

    async def test_review_requires_solved(self):
        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        with self.assertRaises(UserError):
            await scenario.action_review_schedule()

    async def test_review_returns_scenario_scoped_gantt_action(self):
        await self._confirm_mo()
        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        await scenario.action_solve()
        action = await scenario.action_review_schedule()
        # Opens the proposal Gantt action scoped to THIS scenario's lines.
        self.assertEqual(action.get("identifier"), "scheduling_line_gantt_action")
        self.assertEqual(action.get("model"), "SchedulingScenarioLine")
        self.assertIn(f"scenario__eq={scenario.id}", action.get("global_filter") or "")

    async def test_reset_to_draft_clears_lines(self):
        await self._confirm_mo()
        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        await scenario.action_solve()
        await scenario.action_draft()

        scenario = await self.Scenario.filter(id=scenario.id).first()
        self.assertEqual(scenario.state, "Draft")
        Line = get_model("SchedulingScenarioLine")
        self.assertEqual(await Line.filter(scenario=scenario.id).count(), 0)

    # --- the Applied freeze (SchedulingScenario._controlled_edits) — run as a real planner
    # role, since the harness's ambient elevate() bypasses the freeze.

    async def _applied(self):
        await self._confirm_mo()
        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        await scenario.action_solve()
        await scenario.action_apply_schedule()
        return await self.Scenario.filter(id=scenario.id).first()

    async def test_applied_settings_are_frozen(self):
        scenario = await self._applied()
        async with self.act_as_role("mrp_manager_group"):
            type(self).env.active_company_ids = frozenset({scenario.company_id})
            with self.assertRaises(UserError):
                await self.Scenario.update([scenario], direction="Just In Time")
            with self.assertRaises(UserError):
                await self.Scenario.delete([scenario])
        scenario = await self.Scenario.filter(id=scenario.id).first()
        self.assertIsNotNone(scenario)
        self.assertEqual(scenario.direction, "As Soon As Possible")

    async def test_applied_scenario_renames_and_discards(self):
        """The label stays editable, and Discard Proposal — which clears the solve metrics
        in the same write as the state — still works on an applied scenario."""
        scenario = await self._applied()
        async with self.act_as_role("mrp_user_group"):
            type(self).env.active_company_ids = frozenset({scenario.company_id})
            await self.Scenario.update([scenario], reference="Renamed")
            scenario = await self.Scenario.filter(id=scenario.id).first()
            await scenario.action_draft()
        scenario = await self.Scenario.filter(id=scenario.id).first()
        self.assertEqual(scenario.reference, "Renamed")
        self.assertEqual(scenario.state, "Draft")
        self.assertEqual(scenario.scheduled_count, 0)
        self.assertIsNone(scenario.solver_used)
