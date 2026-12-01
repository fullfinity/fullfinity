# SPDX-License-Identifier: Apache-2.0
"""What a lead takes from what it is linked to holds however it was raised — not only on
the form.

A form effect runs only when a person changes a field on a screen. A lead raised through the
REST API, an import, the website or an assistant never runs one, so the customer's details,
the stage's probability and the salesperson's team came out missing. Each is an editable
stored compute now; these drive the API path (create with the link only), the caller's own
value standing, a later write of the link deriving again, and the form path.

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k test_lead_derives_on_every_path
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _LeadFixture(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tag = uuid.uuid4().hex[:6]
        Country = get_model("Country")
        cls.country = await Country.filter().order_by("id ASC").first()
        Contact = get_model("Contact")
        cls.customer = (await Contact.create(
            name=f"Derive Customer {cls.tag}", entity_type="Person", is_customer=True,
            email=f"derive-{cls.tag}@example.com", phone="+1 555 0100",
            website="https://derive.example.com", job_position="Buyer",
            street="1 Derive Street", street2="Suite 2", city="Derivetown", zip="12345",
            country=cls.country.id if cls.country else None,
        ))[0]
        cls.other = (await Contact.create(
            name=f"Derive Other {cls.tag}", entity_type="Person", is_customer=True,
            email=f"other-{cls.tag}@example.com", city="Elsewhere",
        ))[0]
        CrmStage = get_model("CrmStage")
        cls.early = (await CrmStage.create(name=f"Early {cls.tag}", sequence=900, probability=20))[0]
        cls.late = (await CrmStage.create(name=f"Late {cls.tag}", sequence=901, probability=80))[0]

    async def _fresh(self, lead):
        return await get_model("CrmLead").filter(id=lead.id).include_archived().first()


class LeadDetailsFromContactTest(_LeadFixture):

    async def test_an_api_lead_carries_the_contacts_details(self):
        lead = (await get_model("CrmLead").create(
            name="API Lead", contact=self.customer.id, contact_type="Existing Customer",
        ))[0]
        lead = await self._fresh(lead)
        self.assertEqual(lead.contact_name, self.customer.name)
        self.assertEqual(lead.email_from, self.customer.email, "blank here is the API lead")
        self.assertEqual(lead.phone, self.customer.phone)
        self.assertEqual(lead.website, self.customer.website)
        self.assertEqual(lead.job_position, "Buyer")
        self.assertEqual(lead.street, "1 Derive Street")
        self.assertEqual(lead.street2, "Suite 2")
        self.assertEqual(lead.city, "Derivetown")
        self.assertEqual(lead.zip, "12345")
        self.assertEqual(lead.country_id, self.customer.country_id)

    async def test_what_the_caller_gives_stands(self):
        lead = (await get_model("CrmLead").create(
            name="Typed Lead", contact=self.customer.id, email_from="typed@example.com",
        ))[0]
        lead = await self._fresh(lead)
        self.assertEqual(lead.email_from, "typed@example.com")
        self.assertEqual(lead.city, "Derivetown", "what was not given is still derived")

        await lead.update(phone="+1 555 0199")
        await lead.update(description="A note")
        lead = await self._fresh(lead)
        self.assertEqual(lead.phone, "+1 555 0199", "an unrelated write keeps a typed value")
        self.assertEqual(lead.email_from, "typed@example.com")

    async def test_a_new_customer_keeps_what_was_typed(self):
        lead = (await get_model("CrmLead").create(
            name="New Customer Lead", contact_type="New Customer",
            company_name="Prospect Ltd", email_from="hello@prospect.example", city="Prospectville",
        ))[0]
        lead = await self._fresh(lead)
        self.assertEqual(lead.email_from, "hello@prospect.example")
        self.assertEqual(lead.city, "Prospectville")

    async def test_changing_the_contact_derives_again(self):
        lead = (await get_model("CrmLead").create(
            name="Switch Lead", contact=self.customer.id, email_from="typed@example.com",
        ))[0]
        await lead.update(contact=self.other.id)
        lead = await self._fresh(lead)
        self.assertEqual(lead.email_from, self.other.email)
        self.assertEqual(lead.city, "Elsewhere")
        self.assertEqual(lead.contact_name, self.other.name)

    async def test_the_form_derives_the_same_details(self):
        CrmLead = get_model("CrmLead")
        lead = (await CrmLead.create(name="Form Lead", contact=self.other.id))[0]
        on_form = await CrmLead.new({"id": lead.id, "contact": self.customer.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("contact")
        self.assertEqual(on_form.email_from, self.customer.email)
        self.assertEqual(on_form.city, "Derivetown")
        for field in ("contact_name", "email_from", "phone", "city", "street"):
            self.assertIn(field, changed, f"{field} derived but never reported to the browser")


class LeadProbabilityFromStageTest(_LeadFixture):

    async def test_an_api_lead_takes_its_stages_probability(self):
        lead = (await get_model("CrmLead").create(name="Staged", stage=self.early.id))[0]
        lead = await self._fresh(lead)
        self.assertEqual(lead.probability, 20.0)

    async def test_moving_the_stage_derives_again_and_stamps_it(self):
        lead = (await get_model("CrmLead").create(name="Mover", stage=self.early.id))[0]
        await lead.update(date_stage_changed=None)
        await lead.update(probability=35)
        lead = await self._fresh(lead)
        self.assertEqual(lead.probability, 35.0, "a probability somebody types stands")

        # A board drag writes only the stage.
        await lead.update(stage=self.late.id)
        lead = await self._fresh(lead)
        self.assertEqual(lead.probability, 80.0)
        self.assertIsNotNone(lead.date_stage_changed, "the move is stamped on every path")

    async def test_resending_the_same_stage_moves_nothing(self):
        """A form save or an import row re-sends the stage the lead already has: neither the
        stamp nor a probability somebody typed may change."""
        lead = (await get_model("CrmLead").create(name="Resent", stage=self.early.id))[0]
        await lead.update(stage=self.late.id)
        stamped = (await self._fresh(lead)).date_stage_changed
        await lead.update(probability=60)
        await lead.update(stage=self.late.id, description="saved again")
        lead = await self._fresh(lead)
        self.assertEqual(lead.date_stage_changed, stamped)
        self.assertEqual(lead.probability, 60.0)

    async def test_a_probability_given_with_the_move_stands(self):
        lead = (await get_model("CrmLead").create(
            name="Given", stage=self.early.id, probability=55,
        ))[0]
        self.assertEqual((await self._fresh(lead)).probability, 55.0)
        await lead.update(stage=self.late.id, probability=5)
        self.assertEqual((await self._fresh(lead)).probability, 5.0)

    async def test_marking_lost_keeps_zero(self):
        lead = (await get_model("CrmLead").create(name="Lost One", stage=self.late.id))[0]
        await lead.action_mark_lost()
        lead = await self._fresh(lead)
        self.assertEqual(lead.probability, 0.0)

    async def test_the_form_derives_the_same_probability(self):
        CrmLead = get_model("CrmLead")
        lead = (await CrmLead.create(name="Form Stage", stage=self.early.id))[0]
        on_form = await CrmLead.new({"id": lead.id, "stage": self.late.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("stage")
        self.assertEqual(on_form.probability, 80.0)
        self.assertIn("probability", changed)


class LeadTeamFromSalespersonTest(_LeadFixture):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        SalesTeam = get_model("SalesTeam")
        cls.rep = await cls.ensure_admin_user()
        cls.rep_team = (await SalesTeam.create(name=f"Rep Team {cls.tag}"))[0]
        await cls.rep_team.update(members=[["link", [cls.rep.id]]])
        cls.other_team = (await SalesTeam.create(name=f"Other Team {cls.tag}"))[0]

    async def _first_team_of_rep(self):
        await self.rep.fetch_related("in_sales_teams")
        return self.rep.in_sales_teams[0]

    async def test_an_api_lead_takes_its_salespersons_team(self):
        expected = await self._first_team_of_rep()
        lead = (await get_model("CrmLead").create(name="Owned", user=self.rep.id))[0]
        self.assertEqual((await self._fresh(lead)).team_id, expected.id)

    async def test_a_chosen_team_stands_when_the_salesperson_changes(self):
        lead = (await get_model("CrmLead").create(name="Chosen", team=self.other_team.id))[0]
        self.assertEqual((await self._fresh(lead)).team_id, self.other_team.id)
        await lead.update(user=self.rep.id)
        self.assertEqual((await self._fresh(lead)).team_id, self.other_team.id)

    async def test_a_lead_without_a_team_takes_the_new_salespersons(self):
        expected = await self._first_team_of_rep()
        lead = (await get_model("CrmLead").create(name="Teamless", user=None, team=None))[0]
        await lead.update(user=self.rep.id)
        self.assertEqual((await self._fresh(lead)).team_id, expected.id)

    async def test_the_form_fills_the_team(self):
        CrmLead = get_model("CrmLead")
        expected = await self._first_team_of_rep()
        lead = (await CrmLead.create(name="Form Team", user=None, team=None))[0]
        on_form = await CrmLead.new({"id": lead.id, "user": self.rep.id}, False)
        on_form, _changed = await on_form.trigger_ui_effects("user")
        self.assertEqual(on_form.team.id, expected.id)


class LeadPageCostTest(_LeadFixture):
    """What deriving a page of leads costs: a lead's own create has per-record work (its
    followers, its first message), but deriving the contact's details, the stage's
    probability and the salesperson's team must not add a lookup PER LEAD."""

    _DERIVED_TABLES = ("FROM crmstage", "FROM countrystate", "FROM country ", "FROM salesteam")

    async def test_an_import_of_leads_derives_in_page_wide_queries(self):
        CrmLead = get_model("CrmLead")
        contacts = [self.customer.id, self.other.id]

        async def _derive_cost(count):
            async with self.count_queries() as statements:
                await CrmLead.create([
                    {"name": f"Bulk {i}", "contact": contacts[i % 2], "stage": self.early.id}
                    for i in range(count)
                ])
                await CrmLead.flush()
            return [s for s in statements if any(t in s for t in self._DERIVED_TABLES)]

        one = await _derive_cost(1)
        thirty = await _derive_cost(30)
        self.assertLessEqual(len(thirty) - len(one), 3, "\n".join(thirty))
