# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Marketing automation engine tests — enrolment, the run walk, and engagement branching.
Runs headless under the test license flag; sends ride campaign's queue (never real SMTP)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now


async def _contact_model():
    return await get_model("ModelRegistry").filter(model="Contact").first()


def _email_contains(marker):
    """A filter group scoping an automation's audience to test-owned contacts (the shared
    test DB carries many other contacts)."""
    return {
        "type": "group",
        "match": "ALL",
        "conditions": [{"type": "condition", "field": "email", "operator": "contains", "value": marker}],
    }


async def _automation_campaign(name="Auto Email"):
    Campaign = get_model("Campaign")
    return (await Campaign.create(
        name=name, channel="Email", from_email="news@acme.com", is_automation=True,
        body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi {{ contact.name }}"}}],
    ))[0]


class TestAutomationWalk(TestCase):
    async def _contacts(self, marker, n=3):
        Contact = get_model("Contact")
        out = []
        for i in range(n):
            out.append((await Contact.create(name=f"{marker}{i}", email=f"{marker}{i}@marktest.io"))[0])
        return out

    async def test_enrol_and_linear_walk(self):
        Automation = get_model("Automation")
        AutomationStep = get_model("AutomationStep")
        AutomationParticipant = get_model("AutomationParticipant")
        CampaignRecipient = get_model("CampaignRecipient")

        await self._contacts("walk")
        cm = await _contact_model()
        camp1 = await _automation_campaign("Welcome")
        camp2 = await _automation_campaign("Follow-up")

        auto = (await Automation.create(
            name="Welcome Series", target_model=cm.id, unique_field="email",
            audience_filter=_email_contains("walk"),
        ))[0]
        root = (await AutomationStep.create(
            automation=auto.id, name="Welcome", step_type="Email", trigger_type="Beginning",
            campaign=camp1.id, interval_number=0,
        ))[0]
        await AutomationStep.create(
            automation=auto.id, name="Follow-up", step_type="Email", trigger_type="After Previous",
            parent=root.id, campaign=camp2.id, interval_number=0,
        )
        await auto.action_start()

        # Pass 1: enrol 3 + fire the root Welcome send, schedule the child.
        await Automation.cron_process()
        await self.run_jobs()
        self.assertEqual(len(await AutomationParticipant.filter(automation=auto.id).all()), 3)
        self.assertEqual(len(await CampaignRecipient.filter(campaign=camp1.id).all()), 3)
        self.assertEqual(len(await CampaignRecipient.filter(campaign=camp2.id).all()), 0)

        # Pass 2: the child Follow-up is now due → fires for all 3, participants complete.
        await Automation.cron_process()
        await self.run_jobs()
        self.assertEqual(len(await CampaignRecipient.filter(campaign=camp2.id).all()), 3)
        done = await AutomationParticipant.filter(automation=auto.id, state="Completed").all()
        self.assertEqual(len(done), 3)

    async def test_branch_on_open(self):
        Automation = get_model("Automation")
        AutomationStep = get_model("AutomationStep")
        CampaignRecipient = get_model("CampaignRecipient")

        await self._contacts("branch")
        cm = await _contact_model()
        camp1 = await _automation_campaign("Intro")
        camp_open = await _automation_campaign("Deep Dive")   # sent only to openers

        auto = (await Automation.create(
            name="Branch", target_model=cm.id, audience_filter=_email_contains("branch"),
        ))[0]
        root = (await AutomationStep.create(
            automation=auto.id, name="Intro", step_type="Email", trigger_type="Beginning",
            campaign=camp1.id, interval_number=0,
        ))[0]
        await AutomationStep.create(
            automation=auto.id, name="If Opened", step_type="Email", trigger_type="On Open",
            parent=root.id, campaign=camp_open.id, interval_number=0,
        )
        await auto.action_start()

        await Automation.cron_process()  # enrol + Intro send + schedule the On Open child
        await self.run_jobs()
        intro_recs = await CampaignRecipient.filter(campaign=camp1.id).all()
        self.assertEqual(len(intro_recs), 3)

        # Exactly one recipient opens the Intro.
        opener = intro_recs[0]
        await opener.update(opened=True, state="Opened")

        await Automation.cron_process()  # child On Open fires only for the opener
        await self.run_jobs()
        deep = await CampaignRecipient.filter(campaign=camp_open.id).all()
        self.assertEqual(len(deep), 1)
        self.assertEqual(deep[0].email, opener.email)

    async def test_set_field_action(self):
        Automation = get_model("Automation")
        AutomationStep = get_model("AutomationStep")
        Contact = get_model("Contact")

        c = (await Contact.create(name="Solo", email="solo@setfield.marktest.io"))[0]
        cm = await _contact_model()
        auto = (await Automation.create(
            name="Setter", target_model=cm.id, audience_filter=_email_contains("setfield.marktest.io"),
        ))[0]
        await AutomationStep.create(
            automation=auto.id, name="Set phone", step_type="Set Field", trigger_type="Beginning",
            field_to_set="phone", field_value="+15550000000", interval_number=0,
        )
        await auto.action_start()
        await Automation.cron_process()
        await self.run_jobs()

        c = await Contact.filter(id=c.id).first()
        self.assertEqual(c.phone, "+15550000000")


class TestFlowApi(TestCase):
    async def test_flow_data_and_step_mutations(self):
        Automation = get_model("Automation")
        cm = await _contact_model()
        auto = (await Automation.create(name="Flow", target_model=cm.id if cm else None))[0]

        # Empty automation → data shape with palette + options, no nodes.
        data = await Automation.flow_data(automation_id=auto.id)
        self.assertEqual(data["automation"]["name"], "Flow")
        self.assertIn("Email", data["palette"]["step_types"])
        self.assertEqual(data["nodes"], [])

        # Add a root, then a child.
        root = await Automation.add_step(automation_id=auto.id, parent_id=None)
        self.assertIn("id", root)
        child = await Automation.add_step(automation_id=auto.id, parent_id=root["id"], step_type="Add Tag")

        data = await Automation.flow_data(automation_id=auto.id)
        self.assertEqual(len(data["nodes"]), 2)
        node_by_id = {n["id"]: n for n in data["nodes"]}
        self.assertEqual(node_by_id[root["id"]]["trigger_type"], "Beginning")
        self.assertEqual(node_by_id[child["id"]]["parent_id"], root["id"])

        # Update a step's config.
        await Automation.update_step(step_id=root["id"], vals={"name": "Welcome", "interval_number": 2, "interval_unit": "Days"})
        data = await Automation.flow_data(automation_id=auto.id)
        updated = {n["id"]: n for n in data["nodes"]}[root["id"]]
        self.assertEqual(updated["name"], "Welcome")
        self.assertEqual(updated["interval_number"], 2)

        # Delete the root → its subtree (the child) goes too.
        await Automation.delete_step(step_id=root["id"])
        data = await Automation.flow_data(automation_id=auto.id)
        self.assertEqual(len(data["nodes"]), 0)

    async def test_save_flow_reconciles_tree(self):
        # Explicit-save: create a root + child branch with client temp ids, then a second save
        # that drops the child. A send (Email) step auto-provisions its campaign.
        Automation = get_model("Automation")
        AutomationStep = get_model("AutomationStep")
        cm = await _contact_model()
        auto = (await Automation.create(name="Flow", target_model=cm.id if cm else None))[0]

        fresh = await Automation.save_flow(
            automation_id=auto.id,
            settings={"name": "Flow2", "enrol_mode": "Manual"},
            nodes=[
                {"id": "tmp_1", "parent_id": None, "step_type": "Email", "trigger_type": "Beginning", "name": "Welcome"},
                {"id": "tmp_2", "parent_id": "tmp_1", "step_type": "Add Tag", "trigger_type": "After Previous", "name": "Tag"},
            ],
        )
        steps = await AutomationStep.filter(automation=auto.id).all()
        assert len(steps) == 2, steps
        root = next(s for s in steps if s.name == "Welcome")
        child = next(s for s in steps if s.name == "Tag")
        assert child.parent_id == root.id  # temp parent resolved
        assert root.campaign_id is not None  # send step got its campaign provisioned
        assert (await Automation.filter(id=auto.id).first()).name == "Flow2"
        assert len(fresh["nodes"]) == 2
        # idmap lets the client resolve a temp id → the real step (e.g. to open the just-created
        # campaign's designer in the same click as Save).
        assert fresh["idmap"]["tmp_1"] == root.id

        await Automation.save_flow(
            automation_id=auto.id, settings=None,
            nodes=[{"id": root.id, "parent_id": None, "step_type": "Email", "trigger_type": "Beginning", "name": "Welcome2"}],
        )
        steps2 = await AutomationStep.filter(automation=auto.id).all()
        assert len(steps2) == 1 and steps2[0].name == "Welcome2", steps2

    async def test_set_settings(self):
        Automation = get_model("Automation")
        auto = (await Automation.create(name="S"))[0]
        await Automation.set_settings(automation_id=auto.id, vals={"name": "Renamed", "enrol_mode": "Manual"})
        auto = await Automation.filter(id=auto.id).first()
        self.assertEqual(auto.name, "Renamed")
        self.assertEqual(auto.enrol_mode, "Manual")


class TestAudienceCount(TestCase):
    async def test_audience_count(self):
        Automation = get_model("Automation")
        Contact = get_model("Contact")
        for i in range(3):
            await Contact.create(name=f"ac{i}", email=f"ac{i}@audtest.io")

        total = await Automation.audience_count(target_model="Contact", audience_filter=None)
        self.assertGreaterEqual(total["count"], 3)

        scoped = await Automation.audience_count(
            target_model="Contact",
            audience_filter=_email_contains("@audtest.io"),
        )
        self.assertEqual(scoped["count"], 3)


class TestStatsData(TestCase):
    async def test_stats_data_shape(self):
        Automation = get_model("Automation")
        await Automation.create(name="S1")
        d = await Automation.stats_data()
        self.assertIn("totals", d)
        self.assertIn("automations", d)
        self.assertIn("completion_rate", d["totals"])


class TestStepCampaignProvision(TestCase):
    async def test_send_step_auto_provisions_campaign(self):
        Automation = get_model("Automation")
        AutomationStep = get_model("AutomationStep")
        auto = (await Automation.create(name="Prov"))[0]
        # Adding an Email step provisions a linked automation campaign — never empty.
        res = await Automation.add_step(automation_id=auto.id, step_type="Email")
        step = await AutomationStep.filter(id=res["id"]).first()
        self.assertIsNotNone(step.campaign_id)
        camp = await get_model("Campaign").filter(id=step.campaign_id).first()
        self.assertEqual(camp.channel, "Email")
        self.assertTrue(camp.is_automation)

        # A non-send step (Add Tag) needs no campaign.
        res2 = await Automation.add_step(automation_id=auto.id, step_type="Add Tag")
        step2 = await AutomationStep.filter(id=res2["id"]).first()
        self.assertIsNone(step2.campaign_id)

    async def test_overview_data(self):
        AutomationOverview = get_model("AutomationOverview")
        d = await AutomationOverview._default_get()
        self.assertIn("automations", d)
        self.assertIn("by_automation", d)

    async def test_overview_enrolled_is_for_the_period(self):
        """Enrolled counts the records enrolled in the chosen period, against the period before."""
        from datetime import timedelta

        AutomationOverview = get_model("AutomationOverview")
        ctx = {"default_period": "Last 30 Days"}
        before = await AutomationOverview.new({}, True, ctx=ctx)
        auto = (await get_model("Automation").create(name="Period Enrolment"))[0]
        Participant = get_model("AutomationParticipant")
        await Participant.create([
            {"automation": auto.id, "res_id": 1, "enrolled_at": utc_now()},
            {"automation": auto.id, "res_id": 2, "enrolled_at": utc_now() - timedelta(days=40)},
        ])
        after = await AutomationOverview.new({}, True, ctx=ctx)
        self.assertEqual(after.enrolled, before.enrolled + 1)
        self.assertEqual(after.enrolled_before, before.enrolled_before + 1)


class TestStepConditionErrorDoesNotSend(TestCase):
    """A step's extra condition that could not be evaluated was ignored, so the step EXECUTED —
    an email or SMS to the very people it was meant to exclude, recorded as Processed. The
    run is now marked Error with the reason, and nothing is sent."""

    async def test_an_unevaluable_condition_errors_the_run_and_sends_nothing(self):
        Automation = get_model("Automation")
        AutomationRun = get_model("AutomationRun")
        CampaignRecipient = get_model("CampaignRecipient")
        Contact = get_model("Contact")
        await Contact.create(name="cond0", email="cond0@marktest.io")
        cm = await _contact_model()
        camp = await _automation_campaign("Conditional")
        auto = (await Automation.create(
            name="Broken Condition", target_model=cm.id, unique_field="email",
            audience_filter=_email_contains("cond0"),
        ))[0]
        step = (await get_model("AutomationStep").create(
            automation=auto.id, name="Only VIPs", step_type="Email", trigger_type="Beginning",
            campaign=camp.id, interval_number=0,
            extra_filter={"type": "group", "match": "ALL", "conditions": [
                {"type": "condition", "field": "name", "operator": "sounds like", "value": "x"},
            ]},
        ))[0]
        await auto.action_start()

        await Automation.cron_process()
        await self.run_jobs()

        runs = await AutomationRun.filter(step=step.id).all()
        self.assertTrue(runs, "the participant was never enrolled")
        self.assertTrue(all(r.state == "Error" for r in runs), [r.state for r in runs])
        self.assertTrue(all(r.error_message for r in runs))
        self.assertEqual(await CampaignRecipient.filter(campaign=camp.id).all(), [],
                         "the step sent although its condition could not be evaluated")
