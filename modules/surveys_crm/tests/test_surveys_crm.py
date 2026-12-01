# SPDX-License-Identifier: Apache-2.0
"""surveys_crm — a completed response on a lead-gen survey creates a mapped CrmLead."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSurveysCrm(TestCase):
    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

    async def _lead_gen_survey(self):
        Survey = get_model("Survey")
        SurveyQuestion = get_model("SurveyQuestion")
        survey = (await Survey.create([{
            "title": "Contact Us", "state": "Open",
            "access_mode": "Anyone with the link", "create_lead": True,
        }]))[0]
        name = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "Short Text",
                                              "title": "Your name", "lead_field": "Contact Name", "sequence": 10}]))[0]
        email = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "Short Text",
                                               "title": "Your email", "lead_field": "Email", "sequence": 20}]))[0]
        note = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "Long Text",
                                              "title": "What do you need?", "lead_field": "Notes", "sequence": 30}]))[0]
        return survey, name, email, note

    async def test_response_creates_mapped_lead(self):
        survey, name, email, note = await self._lead_gen_survey()
        response = await survey.record_response({
            name.id: "Ada Lovelace", email.id: "ada@example.com", note.id: "A demo, please",
        })
        refreshed = await get_model("SurveyResponse").filter(id=response.id).first()
        self.assertIsNotNone(refreshed.lead_id, "no lead created for a lead-gen response")

        lead = await get_model("CrmLead").filter(id=refreshed.lead_id).first()
        self.assertEqual(lead.contact_name, "Ada Lovelace")
        self.assertEqual(lead.email_from, "ada@example.com")
        self.assertIn("A demo, please", lead.description)

    async def test_no_lead_when_flag_off(self):
        survey, name, email, note = await self._lead_gen_survey()
        await survey.update(create_lead=False)
        response = await survey.record_response({name.id: "Grace", email.id: "grace@example.com"})
        refreshed = await get_model("SurveyResponse").filter(id=response.id).first()
        self.assertIsNone(refreshed.lead_id)


class TestResponseShowsItsLead(TestCase):
    """The lead a response created is on the response form — before, it was stored and shown
    nowhere, so nothing led from an answer to the lead it became."""

    async def test_response_form_adds_the_generated_lead(self):
        view = await get_model("UiView").filter(identifier="survey_response_form_view_crm").first()
        self.assertIsNotNone(view, "the response form extension must be installed")
        added = [op["value"] for op in view.arch["operations"] if op.get("action") == "add"]
        self.assertIn("lead", [node.get("name") for node in added])
