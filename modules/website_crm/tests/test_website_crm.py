# SPDX-License-Identifier: Apache-2.0
"""Website contact-form submissions are captured as CRM leads (bridge)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestWebsiteCrmLeadCapture(TestCase):
    # --- Legacy path: no field definitions, ids inferred to targets ------------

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

    async def test_an_enquiry_lands_where_someone_will_see_it(self):
        """With Use Leads off the enquiry is an Opportunity — on the pipeline, not in a Leads
        list that is hidden; with it on, a Lead to qualify. Both set here: the demo turns
        Use Leads on, so a test that relied on the default read whatever the demo chose."""
        from fullfinity.engine.middleware import set_param

        Website = get_model("Website")
        for setting, expected in (("false", "Opportunity"), ("true", "Lead")):
            await set_param("crm_use_leads", setting)
            lead = await Website.capture_contact_lead(
                {"name": f"Enquirer {setting}", "email": f"{setting}@example.test"}, {}
            )
            self.assertEqual(lead.type, expected, f"Use Leads {setting}")

    async def test_title_falls_back_to_name(self):
        Website = get_model("Website")
        lead = await Website.capture_contact_lead({"name": "Sam Lead", "email": "sam@example.test"}, {})
        self.assertIsNotNone(lead)
        self.assertEqual(lead.name, "Website enquiry from Sam Lead")

    async def test_empty_submission_creates_nothing(self):
        Website = get_model("Website")
        lead = await Website.capture_contact_lead({"subject": "  "}, {})
        self.assertIsNone(lead)

    # --- Explicit per-field mapping (authored in the section builder) ----------

    async def test_explicit_crm_map_routes_fields(self):
        Website = get_model("Website")
        CrmLead = get_model("CrmLead")

        settings = {
            "fields": [
                {"id": "name", "label": "Full Name", "type": "text", "crm_map": "contact_name"},
                {"id": "email", "label": "Email", "type": "email", "crm_map": "email_from"},
                {"id": "role", "label": "Job Title", "type": "text", "crm_map": "job_position"},
                {"id": "budget", "label": "Budget", "type": "text", "crm_map": ""},  # unmapped
            ]
        }
        submitted = {"name": "Ada", "email": "ada@x.test", "role": "CTO", "budget": "$10k"}

        lead = await Website.capture_contact_lead(submitted, settings)
        self.assertIsNotNone(lead)
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertEqual(lead.contact_name, "Ada")
        self.assertEqual(lead.email_from, "ada@x.test")
        self.assertEqual(lead.job_position, "CTO")
        # Explicitly-unmapped answer is never dropped — it lands in the notes.
        self.assertIn("Budget: $10k", lead.description)
        # No field mapped to the title → synthesized from the contact name.
        self.assertEqual(lead.name, "Website enquiry from Ada")

    async def test_invalid_email_degrades_to_notes(self):
        Website = get_model("Website")
        CrmLead = get_model("CrmLead")

        settings = {
            "fields": [
                {"id": "name", "label": "Name", "type": "text", "crm_map": "contact_name"},
                {"id": "email", "label": "Email", "type": "email", "crm_map": "email_from"},
            ]
        }
        submitted = {"name": "Bo", "email": "not-an-email"}

        lead = await Website.capture_contact_lead(submitted, settings)
        self.assertIsNotNone(lead)  # still created — contact_name identifies the enquirer
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertFalse(lead.email_from)  # bad value not written to the email field
        self.assertIn("Email: not-an-email", lead.description)  # preserved in notes

    async def test_builder_added_field_uses_generated_id(self):
        Website = get_model("Website")
        CrmLead = get_model("CrmLead")

        # A field added in the builder carries only the repeater's generated `_id`.
        settings = {
            "fields": [
                {"_id": "item_a", "label": "Phone", "type": "tel", "crm_map": "phone"},
                {"_id": "item_b", "label": "Name", "type": "text", "crm_map": "contact_name"},
            ]
        }
        submitted = {"item_a": "555-9000", "item_b": "Kai"}

        lead = await Website.capture_contact_lead(submitted, settings)
        self.assertIsNotNone(lead)
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertEqual(lead.phone, "555-9000")
        self.assertEqual(lead.contact_name, "Kai")

    async def test_lead_mappable_fields_shape(self):
        Website = get_model("Website")
        targets = await Website.lead_mappable_fields()
        self.assertTrue(targets)  # bridge installed → non-empty
        values = {t["value"] for t in targets}
        self.assertIn("email_from", values)
        self.assertIn("description", values)
        # Every target advertises its type-compatibility whitelist.
        self.assertTrue(all(t.get("field_types") for t in targets))


class TestWebsiteLeadOwnership(TestCase):
    """Who a website-raised lead lands on.

    A visitor is nobody's salesperson, so CrmLead's "the creator owns it" default
    stands down for these and the bridge decides: the configured salesperson, else
    auto-assign's round-robin, else any sales user.
    """

    async def _sales_user(self, name, email):
        User = get_model("User")
        Group = get_model("Group")
        user = await User.create(name=name, email=email, state="Activated")
        group = await Group.filter(identifier__eq="sales_user_group").first()
        await user.update(groups=[["link", [group.id]]])
        return user

    async def _submit(self):
        Website = get_model("Website")
        return await Website.capture_contact_lead(
            {"name": "Web Visitor", "email": "visitor@example.test"}, {}
        )

    async def test_configured_salesperson_and_team_win(self):
        from fullfinity.engine.context import env_ctx

        CompanyConfig = get_model("CompanyConfig")
        CrmLead = get_model("CrmLead")
        SalesTeam = get_model("SalesTeam")
        env = env_ctx.get()

        owner = await self._sales_user("Web Owner", "webowner@test.fullfinity")
        team = await SalesTeam.create(name="Web Team")
        await CompanyConfig.set_value("website_crm_default_user", owner.id, env.company_id)
        await CompanyConfig.set_value("website_crm_default_team", team.id, env.company_id)
        try:
            lead = await self._submit()
            lead = await CrmLead.filter(id=lead.id).first()
            self.assertEqual(lead.user_id, owner.id)
            self.assertEqual(lead.team_id, team.id)
        finally:
            await CompanyConfig.set_value("website_crm_default_user", None, env.company_id)
            await CompanyConfig.set_value("website_crm_default_team", None, env.company_id)

    async def test_falls_back_to_a_sales_user_when_unset(self):
        """A fresh install never opens the settings screen — the lead still lands."""
        from fullfinity.engine.context import env_ctx

        CompanyConfig = get_model("CompanyConfig")
        CrmLead = get_model("CrmLead")
        env = env_ctx.get()

        rep = await self._sales_user("Fallback Rep", "fallback@test.fullfinity")
        await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)

        lead = await self._submit()
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertIsNotNone(lead.user_id)
        owner = await get_model("User").filter(id=lead.user_id).prefetch_related("groups").first()
        self.assertIn(
            "sales_user_group",
            {g.identifier for g in (owner.groups or [])},
            "the fallback owner must hold the sales right",
        )

    async def test_auto_assign_still_owns_the_choice_when_unset(self):
        """With round-robin on and no configured owner, the bridge must not pre-empt it.

        Asserted on the bridge's own decision rather than the resulting lead: create()
        only round-robins leads that arrive WITHOUT a user, so leaving `user` unset is
        exactly the contract — which team its round-robin then lands on is CRM's
        business, and depends on whatever teams the install already has.
        """
        from fullfinity.engine.context import env_ctx

        Website = get_model("Website")
        CompanyConfig = get_model("CompanyConfig")
        env = env_ctx.get()

        await self._sales_user("Round Robin Rep", "rr@test.fullfinity")
        await CompanyConfig.set_value("crm_auto_assign", True, env.company_id)
        try:
            vals = {}
            await Website._resolve_lead_owner(vals)
            self.assertNotIn("user", vals)
        finally:
            await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)


class _JsonRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestContactFormCapturesWithoutEmail(TestCase):
    """The lead is the record of the enquiry; the notification email is a convenience.
    Neither a blank recipient nor a failing mail server may lose the submission."""

    async def _submit(self, settings, mail_fails=False):
        from unittest.mock import patch

        from fullfinity.modules.website.routes import contact as contact_routes
        from fullfinity.modules.website.routes.contact import ContactController

        section = await get_model("WebsitePageSection").filter().first()
        await section.update(settings_data=settings)

        async def failing_send(*args, **kwargs):
            raise RuntimeError("SMTP down")

        async def quiet_send(*args, **kwargs):
            return None

        OutgoingMailServer = get_model("OutgoingMailServer")
        with patch.object(contact_routes, "verify_solution", lambda payload: True), \
                patch.object(OutgoingMailServer, "send_email", failing_send if mail_fails else quiet_send):
            return await ContactController().submit_contact_form(_JsonRequest({
                "section_id": section.id,
                "fields": {"name": "Rosa Visitor", "email": "rosa@example.test", "message": "Call me"},
            }))

    async def _lead(self):
        return await get_model("CrmLead").filter(email_from="rosa@example.test").first()

    async def test_blank_recipient_still_captures_the_lead(self):
        result = await self._submit({"fields": []})
        self.assertTrue(result["success"])
        self.assertIsNotNone(await self._lead())

    async def test_failed_email_still_captures_the_lead(self):
        result = await self._submit({"send_to_email": "sales@example.test", "fields": []}, mail_fails=True)
        self.assertTrue(result["success"])
        self.assertIsNotNone(await self._lead())

