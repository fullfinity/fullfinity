# SPDX-License-Identifier: Apache-2.0
"""
Settings a deal is born with, how it is scored, and what happens to it when it is lost.

Each test pins a behaviour that used to fail silently:
- a record raised with no type was a "Lead" even with Use Leads off, so it was invisible
  (the Leads list is hidden and the pipeline shows Opportunities only);
- Default Stage / Default Tags were saved and read by nothing;
- a scoring weight or threshold of 0 fell back to its default, a lead nobody had worked
  scored full recent-activity forever, and changing the weights rescored nothing;
- a lost deal is archived, and the Lost filter could not find it;
- the Mark Lost wizard's notes were thrown away, and its count was of wizard records;
- a meeting booked from a lead's activity was not linked to the lead.

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k test_lead_settings_and_lost
"""

import datetime
from pathlib import Path

import yaml

from fullfinity.engine.base import get_model, env_ctx, as_company
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase


async def _use_leads(value: bool):
    await set_param("crm_use_leads", "true" if value else "false")
    params_cache.invalidate(env_ctx.get().db_name)


def _search_filter(identifier):
    """The `filter:` of a search filter node, as shipped in this module's views."""
    def walk(node):
        if isinstance(node, dict):
            if node.get("identifier") == identifier and "filter" in node:
                return node["filter"]
            node = list(node.values())
        if isinstance(node, list):
            for child in node:
                found = walk(child)
                if found:
                    return found
        return None

    for path in (Path(__file__).parent.parent / "views").glob("*.yaml"):
        found = walk(yaml.safe_load(path.read_text()))
        if found:
            return found
    raise AssertionError(f"search filter {identifier} not found")


class TestNewDealDefaults(TestCase):
    async def test_type_follows_use_leads(self):
        CrmLead = get_model("CrmLead")
        try:
            await _use_leads(False)
            lead = await CrmLead.create(name="Untyped, leads off")
            self.assertEqual(lead.type, "Opportunity")

            await _use_leads(True)
            lead = await CrmLead.create(name="Untyped, leads on")
            self.assertEqual(lead.type, "Lead")

            # An explicit type is never overridden.
            lead = await CrmLead.create(name="Explicit", type="Opportunity")
            self.assertEqual(lead.type, "Opportunity")
        finally:
            await _use_leads(False)

    async def test_default_stage_setting_is_applied(self):
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")
        CompanyConfig = get_model("CompanyConfig")
        company_id = self.env.company_id

        chosen = await CrmStage.create(name="Inbox (configured)", sequence=99)
        await CompanyConfig.set_value("crm_default_stage", chosen[0].id, company_id)
        lead = await CrmLead.create(name="Lands in the configured stage")
        self.assertEqual(lead.stage_id, chosen[0].id)

        # Another team's stage is never forced onto a lead whose board lacks it.
        team = await get_model("SalesTeam").create(name="Elsewhere")
        foreign = await CrmStage.create(name="Elsewhere only", sequence=1, team=team[0].id)
        await CompanyConfig.set_value("crm_default_stage", foreign[0].id, company_id)
        lead = await CrmLead.create(name="No team")
        self.assertNotEqual(lead.stage_id, foreign[0].id)

    async def test_default_tags_setting_is_applied(self):
        CrmLead = get_model("CrmLead")
        CrmTag = get_model("CrmTag")
        CompanyConfig = get_model("CompanyConfig")

        tag = await CrmTag.create(name="Inbound (configured)")
        await CompanyConfig.set_value("crm_default_tags", [tag[0].id], self.env.company_id)

        lead = await CrmLead.create(name="Tagged by default")
        lead = await CrmLead.filter(id=lead.id).prefetch_related("tags").first()
        self.assertEqual([t.id for t in lead.tags], [tag[0].id])

        # Tags given explicitly win over the default.
        other = await CrmTag.create(name="Chosen")
        lead = await CrmLead.create(name="Own tags", tags=[["link", [other[0].id]]])
        lead = await CrmLead.filter(id=lead.id).prefetch_related("tags").first()
        self.assertEqual([t.id for t in lead.tags], [other[0].id])


class TestScoringSettings(TestCase):
    async def test_zero_weight_switches_a_factor_off(self):
        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        company_id = self.env.company_id
        for key in ("crm_score_weight_engagement", "crm_score_weight_quality", "crm_score_weight_readiness"):
            await CompanyConfig.set_value(key, 0, company_id)
        await CompanyConfig.set_value("crm_score_weight_priority", 25, company_id)

        # Only priority counts now: "High" scores 100 whatever else the lead lacks.
        lead = await CrmLead.create(name="Priority only", priority="High", probability=0)
        self.assertEqual(lead.lead_score, 100)

    async def test_zero_threshold_is_honoured(self):
        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        company_id = self.env.company_id
        await CompanyConfig.set_value("crm_score_threshold_hot", 0, company_id)
        lead = await CrmLead.create(name="Everything is hot")
        self.assertEqual(lead.lead_score_category, "Hot")

    async def test_untouched_lead_decays_from_its_creation(self):
        """A lead nobody acted on is as quiet as it is old — not "active today" forever."""
        CrmLead = get_model("CrmLead")
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        scores = []
        for created in (now, now - datetime.timedelta(days=60)):
            lead = await CrmLead.new({"name": "Untouched", "created_date": created})
            await lead.hydrate_calculated_fields(only_fields={"meetings_count", "days_since_last_activity"})
            self.assertIsNone(lead.days_since_last_activity)
            scores.append(await lead._calculate_engagement_score())
        fresh, stale = scores
        self.assertLess(stale, fresh)

    async def test_completing_an_activity_stamps_last_activity(self):
        CrmLead = get_model("CrmLead")
        lead = await CrmLead.create(name="Worked")
        self.assertIsNone(lead.date_action_last)
        activity = await get_model("Activity").create(
            name="Call them",
            activity_type=await get_model("ActivityType").filter(identifier="activity_call").first(),
            deadline=datetime.date.today(),
            assigned_to=await self.ensure_admin_user(),
            model="CrmLead",
            record=lead.id,
        )
        await activity[0].action_done()
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertIsNotNone(lead.date_action_last)

    async def test_saving_new_weights_rescores_existing_deals(self):
        CrmLead = get_model("CrmLead")
        lead = await CrmLead.create(name="Rescore me", priority="High", probability=0)
        before = lead.lead_score
        self.assertLess(before, 100)

        # Saved as a manager saves it: for the company they are working in.
        with as_company(lead.company_id):
            await self._save_weights()

        lead = await CrmLead.filter(id=lead.id).first()
        self.assertEqual(lead.lead_score, 100)
        self.assertEqual(lead.lead_score_category, "Hot")

    async def _save_weights(self):
        config = await get_model("Configuration").new({
            "crm_score_weight_engagement": 0,
            "crm_score_weight_quality": 0,
            "crm_score_weight_readiness": 0,
            "crm_score_weight_priority": 25,
        })
        await config.action_save()


class TestLostDeals(TestCase):
    async def test_lost_filter_finds_archived_lost_deals(self):
        CrmLead = get_model("CrmLead")
        lead = await CrmLead.create(name="Will be lost", type="Opportunity")
        await lead[0].action_mark_lost()

        lead = await CrmLead.filter(id=lead.id).include_archived().first()
        self.assertFalse(lead.active)
        for filter_identifier in ("lost_filter", "reports_lost_filter"):
            expression = _search_filter(filter_identifier)
            found = await CrmLead.filter(eval_q(expression, {})).all()
            self.assertIn(lead.id, [r.id for r in found], filter_identifier)

    async def test_wizard_keeps_notes_and_counts_deals(self):
        CrmLead = get_model("CrmLead")
        reason = await get_model("LostReason").create(name="Too expensive (test)")
        leads = await CrmLead.create([
            {"name": "Lost A", "type": "Opportunity"},
            {"name": "Lost B", "type": "Opportunity"},
        ])
        wizard = await get_model("MarkLostWizard").new(
            {"lost_reason": reason[0].id, "notes": "Went with a cheaper vendor."},
            ctx={"active_model": "CrmLead", "active_ids": [l.id for l in leads]},
        )

        result = await wizard.action_confirm()

        self.assertEqual(result["notify"], "Leads marked as lost.")
        for lead in leads:
            note = await get_model("Message").filter(
                model="CrmLead", document=lead.id, message_type="Note"
            ).order_by("id DESC").first()
            self.assertIsNotNone(note, "the wizard's notes did not reach the deal")
            self.assertIn("Went with a cheaper vendor.", note.content)


class TestMeetingFromLeadActivity(TestCase):
    async def test_booked_meeting_belongs_to_the_lead(self):
        CrmLead = get_model("CrmLead")
        lead = await CrmLead.create(name="Meet them")
        activity = await get_model("Activity").create(
            name="Demo",
            activity_type=await get_model("ActivityType").filter(identifier="activity_meeting").first(),
            deadline=datetime.date.today(),
            assigned_to=await self.ensure_admin_user(),
            model="CrmLead",
            record=lead.id,
        )
        result = await activity[0].action_type_action()

        meeting = await get_model("Meeting").filter(id=result["record_id"]).first()
        self.assertEqual(meeting.lead_id, lead.id)
        lead = await CrmLead.filter(id=lead.id).first()
        await lead.hydrate_calculated_fields(only_fields={"meetings_count"})
        self.assertEqual(lead.meetings_count, 1)


class TestDemoDeals(TestCase):
    async def test_a_linked_customer_is_an_existing_customer(self):
        """The form shows the Customer picker only for "Existing Customer"; a demo deal
        linking a contact under "New Customer" hides it while New Quotation still uses it."""
        demo = Path(__file__).parent.parent / "demo"
        for path in demo.glob("*.yaml"):
            for record in yaml.safe_load(path.read_text()) or []:
                if record.get("data_type") == "CrmLead" and record.get("contact"):
                    self.assertEqual(
                        record.get("contact_type"), "Existing Customer", record["identifier"]
                    )
