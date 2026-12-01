# SPDX-License-Identifier: Apache-2.0
"""CRM lead merge + activity plans."""

from fullfinity.engine.testing import TestCase
from datetime import date, timedelta

from fullfinity.engine.base import AccessError, UserError, ValidationError, get_model


class TestLeadMerge(TestCase):
    async def test_merge_reassigns_fills_and_archives(self):
        CrmLead = get_model("CrmLead")
        Activity = get_model("Activity")
        ActivityType = get_model("ActivityType")

        survivor = await CrmLead.create(name="Acme (primary)")
        dup = await CrmLead.create(
            name="Acme dup",
            email_from="info@acme.test",
            phone="555-1000",
        )
        admin = await self.ensure_admin_user()
        atype = await ActivityType.filter().first() or await ActivityType.create(name="Call")
        act = await Activity.create(
            name="Follow up",
            activity_type=atype,
            model="CrmLead",
            record=dup.id,
            assigned_to=admin,
        )

        Message = get_model("Message")
        note = (await Message.create(model="CrmLead", document=dup.id, message_type="Note",
                                     content="Asked for a call back"))[0]
        await dup.update(phone="555-1000")  # leaves a change-log entry on the duplicate
        log_before = [m.id for m in await Message.filter(
            model="CrmLead", document=dup.id, message_type="Tracking").all()]
        self.assertTrue(log_before)

        await survivor.merge_leads([dup.id])

        # The conversation moves to the survivor; the change log stays with the lead it describes.
        self.assertEqual((await Message.filter(id=note.id).first()).document, survivor.id)
        # (Archiving the duplicate adds an entry of its own; every earlier one is still there.)
        still = {m.document for m in await Message.filter(id__in=log_before).all()}
        self.assertEqual(still, {dup.id})

        # Activity moved to the survivor.
        act = await Activity.filter(id=act.id).first()
        self.assertEqual(act.record, survivor.id)

        # Blank survivor fields filled from the duplicate.
        survivor = await CrmLead.filter(id=survivor.id).first()
        self.assertEqual(survivor.email_from, "info@acme.test")
        self.assertEqual(survivor.phone, "555-1000")

        # Duplicate archived.
        dup = await CrmLead.filter(id=dup.id).include_archived().first()
        self.assertFalse(dup.active)


class TestActivityPlan(TestCase):
    """Launching an activity plan schedules one activity per step, per lead."""

    async def _plan(self, steps, name="Onboarding"):
        ActivityPlan = get_model("ActivityPlan")
        ActivityPlanLine = get_model("ActivityPlanLine")
        plan = await ActivityPlan.create(name=name)
        for seq, vals in enumerate(steps, start=1):
            await ActivityPlanLine.create(plan=plan, sequence=seq * 10, **vals)
        return plan

    async def _types(self):
        ActivityType = get_model("ActivityType")
        call = await ActivityType.filter(identifier="activity_call").first()
        email = await ActivityType.filter(identifier="activity_email").first()
        return call, email

    async def test_wizard_launch_schedules_every_step_on_every_lead(self):
        CrmLead = get_model("CrmLead")
        Activity = get_model("Activity")
        call, email = await self._types()
        rep = await self.ensure_admin_user()
        specialist = await self.role_user("sales_user_group", email="specialist@test.fullfinity")

        plan = await self._plan(
            [
                {"activity_type": call, "summary": "Intro call", "note": "Ask about budget.",
                 "delay_days": 0, "assign_to": "Salesperson"},
                {"activity_type": email, "delay_days": 3, "assign_to": "Launching User"},
                {"activity_type": call, "summary": "Pricing review", "delay_days": 7,
                 "assign_to": "Specific User", "user": specialist},
            ]
        )
        owned = await CrmLead.create(name="Owned lead", user=rep)
        unowned = await CrmLead.create(name="Unowned lead")
        await unowned.update(user=None)
        start = date(2026, 3, 2)

        async with self.act_as_role("sales_manager_group", email="launcher@test.fullfinity") as launcher:
            wizard = await get_model("ActivityPlanLaunchWizard").new(
                {"plan": plan, "start_date": start},
                ctx={"active_model": "CrmLead", "active_ids": [owned.id, unowned.id]},
            )
            result = await wizard.action_launch()
        self.assertEqual(result["type"], "close")

        def by_name(acts):
            return {a.name: a for a in acts}

        owned_acts = by_name(await Activity.filter(model="CrmLead", record=owned.id).all())
        self.assertEqual(set(owned_acts), {"Intro call", email.name, "Pricing review"})
        self.assertEqual(owned_acts["Intro call"].deadline, start)
        self.assertEqual(owned_acts["Intro call"].description, "Ask about budget.")
        self.assertEqual(owned_acts["Intro call"].assigned_to_id, rep.id)
        self.assertEqual(owned_acts["Intro call"].activity_type_id, call.id)
        # A blank summary takes the activity type's name.
        self.assertEqual(owned_acts[email.name].deadline, date(2026, 3, 5))
        self.assertEqual(owned_acts[email.name].assigned_to_id, launcher.id)
        self.assertEqual(owned_acts["Pricing review"].deadline, date(2026, 3, 9))
        self.assertEqual(owned_acts["Pricing review"].assigned_to_id, specialist.id)

        # No salesperson: a "Salesperson" step falls back to whoever launched the plan.
        unowned_acts = by_name(await Activity.filter(model="CrmLead", record=unowned.id).all())
        self.assertEqual(len(unowned_acts), 3)
        self.assertEqual(unowned_acts["Intro call"].assigned_to_id, launcher.id)
        self.assertEqual(unowned_acts["Pricing review"].assigned_to_id, specialist.id)

        # The lead's next-activity date follows the earliest scheduled step.
        owned = await CrmLead.filter(id=owned.id).first()
        self.assertEqual(owned.next_activity_date, start)

    async def test_start_date_defaults_to_today(self):
        CrmLead = get_model("CrmLead")
        Activity = get_model("Activity")
        call, _ = await self._types()
        rep = await self.ensure_admin_user()
        plan = await self._plan([{"activity_type": call, "summary": "Chase", "delay_days": 2}])
        lead = await CrmLead.create(name="Today lead", user=rep)

        created = await get_model("CrmLead").apply_activity_plan([lead], plan)
        self.assertEqual(len(created), 1)
        act = await Activity.filter(model="CrmLead", record=lead.id).first()
        self.assertEqual(act.deadline, date.today() + timedelta(days=2))

    async def test_launcher_receives_the_whole_selection(self):
        from fullfinity.engine.models import is_recordset_method

        CrmLead = get_model("CrmLead")
        # Declared over the recordset: a toolbar click is ONE call with every ticked row,
        # not one call per row keeping only the last wizard.
        self.assertTrue(is_recordset_method(CrmLead, "action_launch_activity_plan"))
        a = await CrmLead.create(name="Button lead A")
        b = await CrmLead.create(name="Button lead B")
        result = await CrmLead.action_launch_activity_plan([a, b])
        self.assertEqual(result["type"], "wizard")
        self.assertEqual(result["model"], "ActivityPlanLaunchWizard")
        self.assertEqual(result["ctx"]["active_ids"], [a.id, b.id])

    async def test_plan_without_steps_is_refused(self):
        plan = await get_model("ActivityPlan").create(name="Empty plan")
        lead = await get_model("CrmLead").create(name="Empty plan lead")
        with self.assertRaises(UserError):
            await get_model("CrmLead").apply_activity_plan([lead], plan)
        self.assertEqual(
            await get_model("Activity").filter(model="CrmLead", record=lead.id).count(), 0
        )

    async def test_specific_user_step_needs_a_user(self):
        call, _ = await self._types()
        plan = await get_model("ActivityPlan").create(name="Bad plan")
        with self.assertRaises(ValidationError):
            await get_model("ActivityPlanLine").create(
                plan=plan, activity_type=call, assign_to="Specific User"
            )

    async def test_negative_offset_is_refused(self):
        call, _ = await self._types()
        plan = await get_model("ActivityPlan").create(name="Backwards plan")
        with self.assertRaises(ValidationError):
            await get_model("ActivityPlanLine").create(plan=plan, activity_type=call, delay_days=-1)

    async def test_activity_type_proposes_its_lead_time(self):
        """On every path: a step created with only its type takes the type's lead time, a
        number given stands, and changing the type proposes the new one's."""
        call, email = await self._types()
        await call.update(default_scheduled_date=4)
        await email.update(default_scheduled_date=2)
        Line = get_model("ActivityPlanLine")
        plan = await get_model("ActivityPlan").create(name="Lead time plan")

        line = (await Line.create(plan=plan, activity_type=call))[0]
        self.assertEqual((await Line.filter(id=line.id).first()).delay_days, 4)

        given = (await Line.create(plan=plan, activity_type=call, delay_days=9))[0]
        self.assertEqual((await Line.filter(id=given.id).first()).delay_days, 9)
        await given.update(sequence=30)
        self.assertEqual((await Line.filter(id=given.id).first()).delay_days, 9)

        await given.update(activity_type=email.id)
        self.assertEqual((await Line.filter(id=given.id).first()).delay_days, 2)

        on_form = await Line.new({"id": line.id, "activity_type": email.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("activity_type")
        self.assertEqual(on_form.delay_days, 2)
        self.assertIn("delay_days", changed)

    async def test_step_count(self):
        call, email = await self._types()
        plan = await self._plan([
            {"activity_type": call, "delay_days": 0},
            {"activity_type": email, "delay_days": 1},
        ])
        plan = await get_model("ActivityPlan").filter(id=plan.id).first()
        self.assertEqual(plan.step_count, 2)

    async def test_sales_user_launches_but_cannot_author_plans(self):
        call, _ = await self._types()
        plan = await self._plan([{"activity_type": call, "summary": "Call", "delay_days": 1}])
        async with self.act_as_role("sales_user_group", email="rep@test.fullfinity") as rep:
            lead = await get_model("CrmLead").create(name="Rep lead", user=rep)
            created = await get_model("CrmLead").apply_activity_plan([lead], plan)
            self.assertEqual(len(created), 1)
            with self.assertRaises(AccessError):
                await get_model("ActivityPlan").create(name="Rep plan")
