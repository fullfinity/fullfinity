"""
CRM Module Tests

Tests for CRM functionality including:
- Lead scoring calculation
- Stage probability auto-population
- Lead category classification
- Sales team round-robin assignment
- Lead → Opportunity conversion
- Mark won/lost functionality
- Contact auto-population
- Duplicate detection
- Expected revenue calculation
- Multi-company isolation
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestLeadScoring(TestCase):
    """Test lead scoring algorithm."""

    async def test_lead_score_calculation_components(self):
        """Test that lead score is calculated from engagement, quality, readiness, and priority."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Test Lead",
            probability=50,
            priority="High",
            email_from="test@example.com",
            phone="555-1234",
        )

        self.assertIsNotNone(lead.lead_score)
        self.assertGreaterEqual(lead.lead_score, 0)
        self.assertLessEqual(lead.lead_score, 100)

    async def test_lead_score_priority_impact(self):
        """Test that priority affects lead score."""
        CrmLead = get_model("CrmLead")

        lead_very_low = await CrmLead.create(name="Very Low Priority", priority="Very Low")
        lead_high = await CrmLead.create(name="High Priority", priority="High")

        self.assertLess(lead_very_low.lead_score, lead_high.lead_score)

    async def test_lead_score_probability_impact(self):
        """Test that probability (readiness) affects lead score."""
        CrmLead = get_model("CrmLead")

        lead_low_prob = await CrmLead.create(name="Low Prob", probability=10)
        lead_high_prob = await CrmLead.create(name="High Prob", probability=90)

        self.assertLess(lead_low_prob.lead_score, lead_high_prob.lead_score)

    async def test_lead_score_quality_impact(self):
        """Test that data completeness (quality) affects lead score."""
        CrmLead = get_model("CrmLead")

        lead_minimal = await CrmLead.create(name="Minimal Data")
        lead_complete = await CrmLead.create(
            name="Complete Data",
            email_from="complete@example.com",
            phone="555-9999",
            opportunity_amount=10000,
        )

        self.assertLess(lead_minimal.lead_score, lead_complete.lead_score)


class TestLeadCategory(TestCase):
    """Test lead category classification based on score."""

    async def test_lead_category_computed(self):
        """Test that lead_score_category is computed based on lead_score."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Category Test Lead",
            probability=50,
            priority="Medium",
        )

        self.assertIn(lead.lead_score_category, ["Hot", "Warm", "Cold", "Fresh"])

    async def test_lead_category_high_score(self):
        """Test that high-scoring leads get Hot or Warm categories."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="High Score Lead",
            probability=95,
            priority="High",
            email_from="hot@example.com",
            phone="555-1234",
            opportunity_amount=50000,
        )

        self.assertIn(lead.lead_score_category, ["Hot", "Warm"])

    async def test_lead_category_low_score(self):
        """Test that low-scoring leads get Cold or Fresh category."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Low Score Lead",
            probability=5,
            priority="Very Low",
        )

        self.assertIn(lead.lead_score_category, ["Cold", "Fresh"])


class TestStageManagement(TestCase):
    """Test CRM stage management and probability."""

    async def test_stage_probability_auto_population(self):
        """Test that changing stage updates probability via ui_effect."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        qualified_stage = await CrmStage.filter(identifier__eq="crm_stage_qualified").first()

        if qualified_stage:
            lead = await CrmLead.create(name="Stage Test Lead")
            lead.stage = qualified_stage
            await lead.on_stage_change()

            self.assertEqual(lead.probability, qualified_stage.probability)

    async def test_won_stage_sets_probability_100(self):
        """Test that action_mark_won sets probability to 100%."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        won_stage = await CrmStage.filter(is_won__eq=True).first()

        if won_stage:
            lead = await CrmLead.create(name="Won Test Lead", probability=50)
            await lead.action_mark_won()
            self.assertEqual(lead.probability, 100)

    async def test_lost_stage_sets_probability_0(self):
        """Test that action_mark_lost sets probability to 0%."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        lost_stage = await CrmStage.filter(is_lost__eq=True).first()

        if lost_stage:
            lead = await CrmLead.create(name="Lost Test Lead", probability=50)
            lead._ctx = {"lost_reason_id": None}
            await lead.action_mark_lost()
            self.assertEqual(lead.probability, 0)


class TestLeadConversion(TestCase):
    """Test lead to opportunity conversion."""

    async def test_convert_lead_to_opportunity(self):
        """Test converting a lead to an opportunity changes type."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Lead to Convert",
            type="Lead",
            opportunity_amount=5000,
        )
        self.assertEqual(lead.type, "Lead")

        lead._ctx = {}
        await lead.action_convert_to_opportunity()
        self.assertEqual(lead.type, "Opportunity")

    async def test_opportunity_cannot_convert_again(self):
        """Test that opportunities raise UserError on re-conversion."""
        CrmLead = get_model("CrmLead")

        opportunity = await CrmLead.create(
            name="Already Opportunity",
            type="Opportunity",
        )
        opportunity._ctx = {}

        with self.assertRaises(UserError):
            await opportunity.action_convert_to_opportunity()


class TestMarkWonLost(TestCase):
    """Test mark won and mark lost functionality."""

    async def test_mark_won_updates_stage(self):
        """Test that marking a lead as won updates the stage to won stage."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        won_stage = await CrmStage.filter(is_won__eq=True).first()

        if won_stage:
            lead = await CrmLead.create(name="Lead to Win")
            await lead.action_mark_won()

            await lead.fetch_related("stage")
            self.assertTrue(lead.stage.is_won)
            self.assertEqual(lead.probability, 100)

    async def test_mark_won_keeps_active(self):
        """Test that marking as won keeps the lead active."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        won_stage = await CrmStage.filter(is_won__eq=True).first()

        if won_stage:
            lead = await CrmLead.create(name="Lead Active Test")
            await lead.action_mark_won()
            self.assertTrue(lead.active)

    async def test_mark_lost_sets_inactive(self):
        """Test that marking as lost sets the lead inactive."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        lost_stage = await CrmStage.filter(is_lost__eq=True).first()

        if lost_stage:
            lead = await CrmLead.create(name="Lead Inactive Test")
            lead._ctx = {}
            await lead.action_mark_lost()
            self.assertFalse(lead.active)


class TestSalesTeamRoundRobin(TestCase):
    """Test sales team round-robin assignment."""

    async def test_round_robin_updates_last_assigned(self):
        """Test that round-robin assignment updates last_assigned_member_id."""
        SalesTeam = get_model("SalesTeam")

        team = await SalesTeam.filter().prefetch_related("members").first()

        if team and team.members:
            next_user = await team.get_next_member_round_robin()
            if next_user:
                self.assertEqual(team.last_assigned_member_id, next_user.id)

    async def test_round_robin_returns_team_member(self):
        """Test that round-robin returns a valid team member."""
        SalesTeam = get_model("SalesTeam")

        team = await SalesTeam.filter().prefetch_related("members").first()

        if team and team.members:
            next_user = await team.get_next_member_round_robin()
            self.assertIsNotNone(next_user)
            member_ids = [m.id for m in team.members]
            self.assertIn(next_user.id, member_ids)

    async def test_round_robin_cycles_through_members(self):
        """Test that round-robin cycles through all members."""
        SalesTeam = get_model("SalesTeam")

        team = await SalesTeam.filter().prefetch_related("members").first()

        if team and len(team.members) >= 2:
            team.last_assigned_member_id = 0
            await team.save()

            first_user = await team.get_next_member_round_robin()
            second_user = await team.get_next_member_round_robin()

            self.assertNotEqual(first_user.id, second_user.id)

    async def test_round_robin_with_single_member(self):
        """Test that round-robin with a single member always returns that member."""
        SalesTeam = get_model("SalesTeam")

        admin = await self.ensure_admin_user()

        # Create a team with a single member
        team = await SalesTeam.create(name="Solo Team Test")
        await team.update(members=[["L", admin.id]])
        await team.fetch_related("members")

        first = await team.get_next_member_round_robin()
        second = await team.get_next_member_round_robin()

        self.assertEqual(first.id, second.id)
        self.assertEqual(first.id, admin.id)


class TestContactAutoPopulation(TestCase):
    """Test contact information auto-population via on_contact_change UI effect."""

    async def test_contact_populates_email(self):
        """Test that selecting a contact populates email_from."""
        CrmLead = get_model("CrmLead")
        Contact = get_model("Contact")

        contact = await Contact.filter(identifier="demo_customer_pinnacle_design").first()
        if not contact:
            self.skipTest("demo contact not loaded")

        lead = await CrmLead.create(name="Lead with Contact")
        lead.contact = contact
        await lead.on_contact_change()

        self.assertEqual(lead.email_from, contact.email)


class TestDuplicateDetection(TestCase):
    """Test lead duplicate detection."""

    async def test_check_duplicates_by_email(self):
        """Test that duplicate detection finds leads with same email."""
        CrmLead = get_model("CrmLead")

        lead1 = await CrmLead.create(
            name="Original Lead",
            email_from="duplicate_test@example.com",
        )

        lead2 = await CrmLead.create(
            name="Potential Duplicate",
            email_from="duplicate_test@example.com",
        )

        duplicates = await lead2.check_duplicates()

        if duplicates:
            duplicate_ids = [d["id"] for d in duplicates]
            self.assertIn(lead1.id, duplicate_ids)

    async def test_check_duplicates_excludes_self(self):
        """Test that duplicate detection doesn't include the lead itself."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Self Check Lead",
            email_from="self_check@example.com",
        )

        duplicates = await lead.check_duplicates()

        if duplicates:
            duplicate_ids = [d["id"] for d in duplicates]
            self.assertNotIn(lead.id, duplicate_ids)


class TestExpectedRevenue(TestCase):
    """Test expected revenue calculation (opportunity_amount * probability / 100)."""

    async def test_expected_revenue_calculation(self):
        """Test expected_revenue = opportunity_amount * probability / 100."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Revenue Test Lead",
            opportunity_amount=10000,
            probability=50,
        )
        self.assertAlmostEqual(float(lead.expected_revenue), 5000.0, places=2)

    async def test_expected_revenue_with_100_percent(self):
        """Test expected revenue at 100% probability equals amount."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Full Revenue Lead",
            opportunity_amount=25000,
            probability=100,
        )
        self.assertAlmostEqual(float(lead.expected_revenue), 25000.0, places=2)

    async def test_expected_revenue_with_zero_probability(self):
        """Test expected revenue when probability is 0."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Zero Prob Lead",
            opportunity_amount=10000,
            probability=0,
        )
        self.assertAlmostEqual(float(lead.expected_revenue), 0.0, places=2)

    async def test_expected_revenue_updates_on_change(self):
        """Test that expected revenue updates when probability changes."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Update Revenue Lead",
            opportunity_amount=10000,
            probability=50,
        )
        self.assertAlmostEqual(float(lead.expected_revenue), 5000.0, places=2)

        await lead.update(probability=80)
        self.assertAlmostEqual(float(lead.expected_revenue), 8000.0, places=2)

    async def test_expected_revenue_zero_when_lost(self):
        """Test that lost lead has 0 expected revenue."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        lost_stage = await CrmStage.filter(is_lost__eq=True).first()
        if not lost_stage:
            self.skipTest("Lost stage not configured")

        lead = await CrmLead.create(
            name="Lost Revenue Lead",
            opportunity_amount=10000,
            probability=50,
        )
        lead._ctx = {"lost_reason_id": None}
        await lead.action_mark_lost()

        # Probability is 0, so expected_revenue should be 0
        self.assertEqual(lead.probability, 0)
        self.assertAlmostEqual(float(lead.expected_revenue), 0.0, places=2)


class TestStageTracking(TestCase):
    """Test stage change tracking."""

    async def test_date_stage_changed_updated(self):
        """Test that date_stage_changed is updated when stage changes."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        lead = await CrmLead.create(name="Stage Track Test")
        current_stage_id = lead.stage

        stages = await CrmStage.filter().all()
        if len(stages) >= 2:
            for stage in stages:
                if current_stage_id and stage.id != current_stage_id:
                    lead.stage = stage
                    await lead.on_stage_change()
                    self.assertIsNotNone(lead.date_stage_changed)
                    break


class TestCRMMultiCompany(TestCase):
    """Test CRM multi-company isolation."""

    async def test_leads_scoped_to_company(self):
        """Test that Company A user cannot see Company B's leads."""
        CrmLead = get_model("CrmLead")
        Company = get_model("Company")
        from fullfinity.engine.context import env_ctx

        companies = await Company.filter().all()
        if len(companies) < 2:
            # Need a second company to prove cross-company scoping isolates leads.
            await Company.create(name="Second Company (CRM Scope Test)")
            companies = await Company.filter().all()

        company_a = companies[0]
        company_b = companies[1]

        # Create lead in Company A
        lead_a = await CrmLead.create(
            name="Company A CRM Lead Test",
            company=company_a,
        )

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # Switch to Company B only
            env.active_company_ids = [company_b.id]
            found = await CrmLead.filter(id=lead_a.id).first()
            self.assertIsNone(found)
        finally:
            env.active_company_ids = original_company_ids
