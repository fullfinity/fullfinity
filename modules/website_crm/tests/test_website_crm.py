"""Website contact-form submissions are captured as CRM leads (bridge)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestWebsiteCrmLeadCapture(TestCase):
    async def test_contact_submission_creates_lead(self):
        Website = get_model("Website")
        CrmLead = get_model("CrmLead")

        fields = {
            "name": "Dana Prospect",
            "email": "dana@example.test",
            "phone": "555-2020",
            "subject": "Quote request",
            "message": "Please send pricing for 50 units.",
        }
        lead = await Website.capture_contact_lead(fields, {})

        self.assertIsNotNone(lead)
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertEqual(lead.name, "Quote request")  # subject → title
        self.assertEqual(lead.contact_name, "Dana Prospect")
        self.assertEqual(lead.email_from, "dana@example.test")
        self.assertEqual(lead.phone, "555-2020")
        self.assertEqual(lead.type, "Lead")

    async def test_title_falls_back_to_name(self):
        Website = get_model("Website")
        lead = await Website.capture_contact_lead({"name": "Sam Lead", "email": "sam@example.test"}, {})
        self.assertIsNotNone(lead)
        self.assertEqual(lead.name, "Website enquiry from Sam Lead")

    async def test_empty_submission_creates_nothing(self):
        Website = get_model("Website")
        lead = await Website.capture_contact_lead({"subject": "  "}, {})
        self.assertIsNone(lead)
