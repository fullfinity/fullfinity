"""CRM lead merge + activity plans."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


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

        await survivor.merge_leads([dup.id])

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
    async def test_apply_plan_creates_activities(self):
        CrmLead = get_model("CrmLead")
        ActivityPlan = get_model("ActivityPlan")
        ActivityPlanLine = get_model("ActivityPlanLine")
        ActivityType = get_model("ActivityType")
        Activity = get_model("Activity")

        atype = await ActivityType.filter().first() or await ActivityType.create(name="Call")
        plan = await ActivityPlan.create(name="Onboarding")
        await ActivityPlanLine.create(plan=plan, activity_type=atype, summary="Intro call", delay_days=1)
        await ActivityPlanLine.create(plan=plan, activity_type=atype, summary="Demo", delay_days=7)

        admin = await self.ensure_admin_user()
        lead = await CrmLead.create(name="Plan Lead", user=admin)
        created = await lead.apply_activity_plan(plan)
        self.assertEqual(len(created), 2)

        acts = await Activity.filter(model="CrmLead", record=lead.id).all()
        self.assertEqual(len(acts), 2)
        self.assertIn("Intro call", {a.name for a in acts})
