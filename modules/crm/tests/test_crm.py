# SPDX-License-Identifier: Apache-2.0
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
        """Moving a lead to a stage takes the stage's probability — on every path."""
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")

        qualified_stage = await CrmStage.filter(identifier__eq="crm_stage_qualified").first()

        if not qualified_stage:
            self.skipTest("qualified stage not seeded")
        lead = await CrmLead.create(name="Stage Test Lead")
        await lead.update(stage=qualified_stage.id)
        lead = await CrmLead.filter(id=lead.id).first()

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
            await lead.with_ctx(lost_reason_id=None).action_mark_lost()
            self.assertEqual(lead.probability, 0)

    async def test_deleting_a_stage_never_deletes_its_leads(self):
        """A stage was declared CASCADE: deleting one silently deleted every lead in it.
        The delete is refused while it still holds leads (the HTTP layer reports it)."""
        import asyncpg

        stage = await get_model("CrmStage").create(name="Doomed Stage")
        await get_model("CrmLead").create(name="Lead In Doomed Stage", stage=stage.id)
        # Either refusal: Postgres reports a RESTRICT key as a restrict violation where its own
        # version defers the check (NO ACTION) as a foreign-key violation — the same refusal.
        with self.assertRaises((asyncpg.exceptions.ForeignKeyViolationError,
                                asyncpg.exceptions.RestrictViolationError)):
            await stage.delete()
        # No read after the refusal: the failed DELETE aborts the transaction (see
        # orm_selftest's test_restrict_refuses_the_delete). The refusal IS the assertion.

    async def test_an_activity_type_never_cascades_into_its_activities(self):
        """Shipped CASCADE alongside the stage: deleting an activity type deleted every
        activity of that type, on every record."""
        self.assertEqual(get_model("Activity")._fields["activity_type"].on_delete, "RESTRICT")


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

        await lead.action_convert_to_opportunity()
        self.assertEqual(lead.type, "Opportunity")

    async def test_opportunity_cannot_convert_again(self):
        """Test that opportunities raise UserError on re-conversion."""
        CrmLead = get_model("CrmLead")

        opportunity = await CrmLead.create(
            name="Already Opportunity",
            type="Opportunity",
        )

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
        await team.update(members=[["link", admin.id]])
        await team.fetch_related("members")

        first = await team.get_next_member_round_robin()
        second = await team.get_next_member_round_robin()

        self.assertEqual(first.id, second.id)
        self.assertEqual(first.id, admin.id)


class TestContactAutoPopulation(TestCase):
    """The linked contact's details are copied onto the lead (an editable compute)."""

    async def test_contact_populates_email(self):
        """Test that selecting a contact populates email_from."""
        CrmLead = get_model("CrmLead")
        Contact = get_model("Contact")

        contact = await Contact.filter(identifier="demo_customer_pinnacle_design").first()
        if not contact:
            self.skipTest("demo contact not loaded")

        lead = await CrmLead.create(name="Lead with Contact")
        await lead.update(contact=contact.id)
        lead = await CrmLead.filter(id=lead.id).first()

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
        await lead.with_ctx(lost_reason_id=None).action_mark_lost()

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
        current_stage_id = lead.stage_id
        await lead.update(date_stage_changed=None)
        self.assertIsNone((await CrmLead.filter(id=lead.id).first()).date_stage_changed)

        other = await CrmStage.filter(id__neq=current_stage_id, team=None).first()
        if not other:
            self.skipTest("only one stage available")
        # A board drag writes only the stage — the move is still stamped.
        await lead.update(stage=other.id)
        self.assertIsNotNone((await CrmLead.filter(id=lead.id).first()).date_stage_changed)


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


class TestAutoAssign(TestCase):
    """Auto-assignment of salesperson/team on lead creation.

    Regression: the `crm_auto_assign` flag is company_scoped and read via
    CompanyConfig — it was previously declared global (saved to Params) so every read
    returned None and the feature silently never activated. Assignment now happens in
    create() (round-robin advances only on real creation, not on every form open).
    """

    async def _team_with_admin(self):
        SalesTeam = get_model("SalesTeam")
        admin = await self.ensure_admin_user()
        team = await SalesTeam.create(name="Auto Assign Team")
        await team.update(members=[["link", admin.id]])
        return team, admin

    async def test_auto_assign_sets_user_and_team_on_create(self):
        """With the flag on, a lead created without a salesperson gets one + its team."""
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        env = env_ctx.get()
        team, admin = await self._team_with_admin()

        await CompanyConfig.set_value("crm_auto_assign", True, env.company_id)
        try:
            lead = await CrmLead.create(
                name="Auto Assigned Opp", type="Opportunity", team=team.id
            )
            self.assertEqual(lead.user_id, admin.id)
            self.assertEqual(lead.team_id, team.id)
        finally:
            await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)

    async def test_creating_user_owns_the_lead_when_auto_assign_disabled(self):
        """With the flag off (the default), the lead falls to whoever raised it.

        It used to be left blank, so on a fresh install every lead was unowned: it
        matched no "My Pipeline" filter and the salesperson-filtered Overview metrics
        skipped it entirely.
        """
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        env = env_ctx.get()
        team, admin = await self._team_with_admin()

        await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)
        self.act_as(admin)
        lead = await CrmLead.create(
            name="Unassigned Opp", type="Opportunity", team=team.id
        )
        self.assertEqual(lead.user_id, admin.id)

    async def test_default_team_follows_the_creating_users_team(self):
        """A lead raised with no team lands on the creator's own team."""
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        env = env_ctx.get()
        team, admin = await self._team_with_admin()
        await admin.update(in_sales_teams=[["link", [team.id]]])

        await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)
        self.act_as(admin)
        lead = await CrmLead.create(name="Own Team Opp", type="Opportunity")
        self.assertEqual(lead.team_id, team.id)

    async def test_inbound_lead_from_a_non_internal_user_stays_unassigned(self):
        """A website enquiry must not land on the visitor who submitted it.

        website_crm creates leads straight from a public form, so the acting user is
        the public/portal one — not a salesperson. The picker only offers internal
        users and the default honours the same rule, leaving the lead unowned for
        auto-assign or a human to pick up.
        """
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        User = get_model("User")
        env = env_ctx.get()

        visitor = await User.create(
            name="Site Visitor", email="visitor@test.fullfinity", state="Activated"
        )
        await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)
        self.act_as(visitor)
        lead = await CrmLead.create(name="Website enquiry", type="Lead")
        self.assertIsNone(lead.user_id)

    async def test_default_salesperson_does_not_defeat_auto_assign(self):
        """The creating-user default must stay out of the way when the flag is on.

        create() only round-robins leads that arrive WITHOUT a salesperson, so a default
        that always fired would silently kill auto-assign for every form-created lead.
        """
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        SalesTeam = get_model("SalesTeam")
        User = get_model("User")
        env = env_ctx.get()

        admin = await self.ensure_admin_user()
        rep = await User.create(
            name="Round Robin Rep", email="rep@test.fullfinity", state="Activated"
        )
        team = await SalesTeam.create(name="Round Robin Team")
        await team.update(members=[["link", [rep.id]]])

        await CompanyConfig.set_value("crm_auto_assign", True, env.company_id)
        self.act_as(admin)
        try:
            lead = await CrmLead.create(
                name="Round Robin Opp", type="Opportunity", team=team.id
            )
            # The round-robin's pick, NOT the acting user — proving the default stood down.
            self.assertEqual(lead.user_id, rep.id)
        finally:
            await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)

    async def test_explicit_salesperson_not_overridden(self):
        """An explicitly-set salesperson survives even when auto-assign is on."""
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        env = env_ctx.get()
        _team, admin = await self._team_with_admin()

        await CompanyConfig.set_value("crm_auto_assign", True, env.company_id)
        try:
            lead = await CrmLead.create(
                name="Preassigned Opp", type="Opportunity", user=admin.id
            )
            self.assertEqual(lead.user_id, admin.id)
        finally:
            await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)

    async def test_auto_assign_no_explicit_team_skips_empty_teams(self):
        """The real reported failure: a lead created with NO team, while an empty team
        exists ahead of a populated one, must still get assigned.

        The old code grabbed the first team by id — a memberless team (exactly what the
        demo ships) — and gave up when round-robin returned nobody. It must skip empty
        teams and find one with members.
        """
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        SalesTeam = get_model("SalesTeam")
        env = env_ctx.get()
        admin = await self.ensure_admin_user()

        # An empty team created FIRST (lower id) — the shadow that broke auto-assign.
        await SalesTeam.create(name="Empty Team")
        populated = await SalesTeam.create(name="Populated Team")
        await populated.update(members=[["link", admin.id]])

        await CompanyConfig.set_value("crm_auto_assign", True, env.company_id)
        try:
            # No team passed — the exact scenario from the bug report.
            lead = await CrmLead.create(name="No-Team Opp", type="Opportunity")
            self.assertIsNotNone(lead.user_id, "auto-assign left the lead unassigned")
            # The assigned user must be a member of the assigned team.
            self.assertIsNotNone(lead.team_id)
            team = await SalesTeam.filter(id=lead.team_id).prefetch_related("members").first()
            self.assertIn(lead.user_id, [m.id for m in (team.members or [])])
        finally:
            await CompanyConfig.set_value("crm_auto_assign", False, env.company_id)


class TestTeamFollowsSalesperson(TestCase):
    """Picking a salesperson defaults the Sales Team from that person's first team."""

    async def test_team_defaults_from_salesperson(self):
        CrmLead = get_model("CrmLead")
        SalesTeam = get_model("SalesTeam")
        admin = await self.ensure_admin_user()

        team = await SalesTeam.create(name="Follows Team")
        await team.update(members=[["link", admin.id]])

        lead = await CrmLead.create(name="Follow Team Opp", type="Opportunity", user=None, team=None)
        await lead.update(user=admin.id)
        lead = await CrmLead.filter(id=lead.id).first()

        # Team is set to a team the chosen salesperson belongs to.
        self.assertIsNotNone(lead.team_id)
        result_team = await SalesTeam.filter(id=lead.team_id).prefetch_related("members").first()
        member_ids = [m.id for m in (result_team.members or [])]
        self.assertIn(admin.id, member_ids)


class TestMarkLostRequiredReason(TestCase):
    """`crm_lost_reason_required` (company_scoped) forces the lost-reason wizard.

    Regression: the flag was declared global (Params) but read via CompanyConfig, so it
    always resolved to None and Mark Lost never prompted for a reason.
    """

    async def test_mark_lost_opens_wizard_when_required(self):
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        env = env_ctx.get()

        await CompanyConfig.set_value("crm_lost_reason_required", True, env.company_id)
        try:
            lead = await CrmLead.create(name="Needs Reason Opp", type="Opportunity")
            result = await lead.action_mark_lost()

            self.assertIsInstance(result, dict)
            self.assertEqual(result.get("type"), "wizard")
            self.assertEqual(result.get("model"), "MarkLostWizard")

            # The deal is NOT lost yet — it stays active until a reason is supplied.
            still = await CrmLead.filter(id=lead.id).include_archived().first()
            self.assertTrue(still.active)
        finally:
            await CompanyConfig.set_value("crm_lost_reason_required", False, env.company_id)

    async def test_mark_lost_proceeds_with_reason_when_required(self):
        from fullfinity.engine.context import env_ctx

        CrmLead = get_model("CrmLead")
        CompanyConfig = get_model("CompanyConfig")
        CrmStage = get_model("CrmStage")
        LostReason = get_model("LostReason")
        env = env_ctx.get()

        if not await CrmStage.filter(is_lost__eq=True).first():
            self.skipTest("Lost stage not configured")

        await CompanyConfig.set_value("crm_lost_reason_required", True, env.company_id)
        try:
            reason = await LostReason.create(name="Budget frozen")
            lead = await CrmLead.create(name="Has Reason Opp", type="Opportunity")
            result = await lead.action_mark_lost(context={"lost_reason_id": reason.id})

            self.assertIsNone(result)  # no wizard — it went straight to lost
            lost = await CrmLead.filter(id=lead.id).include_archived().first()
            self.assertFalse(lost.active)
            self.assertEqual(lost.probability, 0)
        finally:
            await CompanyConfig.set_value("crm_lost_reason_required", False, env.company_id)


class TestDefaultSalesTeamSeed(TestCase):
    """CRM ships one sales team so a fresh install isn't team-less.

    Without it the Sales Team picker is empty on day one, auto-assign has no team to
    draw a rep from, and website enquiries have no home.
    """

    async def test_default_team_is_shipped(self):
        SalesTeam = get_model("SalesTeam")
        team = await SalesTeam.filter(identifier="crm_sales_team_default").first()
        self.assertIsNotNone(team, "crm/data must ship a default sales team")
        self.assertEqual(team.name, "Sales")

    async def test_default_team_is_shared_across_companies(self):
        """Blank company = shared. Stamped to the installer's company, a second
        company would land right back with no team to pick."""
        SalesTeam = get_model("SalesTeam")
        team = await SalesTeam.filter(identifier="crm_sales_team_default").first()
        self.assertIsNone(team.company_id, "the shipped team must be company-less")
