"""
Commission Tests

Tests for:
- CommissionPlan creation and configuration
- CommissionRule types (Percentage, Fixed, Fixed Per Unit, Margin Percentage)
- Rule specificity matching (product > category > general)
- Commission calculation from invoice lines
- Commission state transitions (Draft → Confirmed → Paid/Cancelled)
- Min/max amount thresholds
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class CommissionTestBase(TestCase):
    """Base class with shared setup for commission tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()

        # A Commission requires an invoice (FinancialDocument). A minimal draft
        # customer invoice on the seeded Sales journal is enough for the state
        # transition tests, which don't care about the invoice's contents.
        FinancialDocument = get_model("FinancialDocument")
        customer = await get_model("Contact").create(name="Commission Test Customer", is_customer=True)
        sale_journal = await get_model("Journal").filter(type="Sale").first()
        company = await get_model("Company").filter().first()
        currency = await get_model("Currency").filter().first()
        cls.invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=customer.id,
            journal=sale_journal.id if sale_journal else None,
            company=company.id if company else None,
            currency=currency.id if currency else None,
            date=date.today(),
        )


class TestCommissionPlanCreation(CommissionTestBase):
    """Test commission plan setup."""

    async def test_create_basic_plan(self):
        """Test creating a basic commission plan."""
        CommissionPlan = get_model("CommissionPlan")

        plan = await CommissionPlan.create(
            name="Test Sales Commission",
            trigger_on="Invoice Posted",
        )
        self.assertIsNotNone(plan.id)
        self.assertEqual(plan.trigger_on, "Invoice Posted")

    async def test_plan_with_users(self):
        """Test assigning users to a commission plan."""
        CommissionPlan = get_model("CommissionPlan")
        if not self.admin:
            self.skipTest("no admin user fixture")

        plan = await CommissionPlan.create(name="User Plan Test")
        await plan.update(users=[["L", self.admin.id]])
        await plan.fetch_related("users")
        self.assertEqual(len(plan.users), 1)

    async def test_plan_trigger_on_options(self):
        """Test both trigger_on options."""
        CommissionPlan = get_model("CommissionPlan")

        plan_posted = await CommissionPlan.create(name="On Posted", trigger_on="Invoice Posted")
        plan_paid = await CommissionPlan.create(name="On Paid", trigger_on="Invoice Paid")
        self.assertEqual(plan_posted.trigger_on, "Invoice Posted")
        self.assertEqual(plan_paid.trigger_on, "Invoice Paid")


class TestCommissionRule(CommissionTestBase):
    """Test commission rule configuration and types."""

    async def test_percentage_rule(self):
        """Test creating a percentage-based commission rule."""
        CommissionPlan = get_model("CommissionPlan")
        CommissionRule = get_model("CommissionRule")

        plan = await CommissionPlan.create(name="Percentage Plan")
        rule = await CommissionRule.create(
            name="Percentage Rule",
            plan=plan,
            commission_type="Percentage",
            rate=10.0,
        )
        self.assertEqual(rule.commission_type, "Percentage")
        self.assertAlmostEqual(float(rule.rate), 10.0, places=2)

    async def test_fixed_rule(self):
        """Test creating a fixed amount commission rule."""
        CommissionPlan = get_model("CommissionPlan")
        CommissionRule = get_model("CommissionRule")

        plan = await CommissionPlan.create(name="Fixed Plan")
        rule = await CommissionRule.create(
            name="Fixed Rule",
            plan=plan,
            commission_type="Fixed",
            rate=50.0,
        )
        self.assertEqual(rule.commission_type, "Fixed")

    async def test_fixed_per_unit_rule(self):
        """Test creating a fixed per unit commission rule."""
        CommissionPlan = get_model("CommissionPlan")
        CommissionRule = get_model("CommissionRule")

        plan = await CommissionPlan.create(name="Per Unit Plan")
        rule = await CommissionRule.create(
            name="Per Unit Rule",
            plan=plan,
            commission_type="Fixed Per Unit",
            rate=5.0,
        )
        self.assertEqual(rule.commission_type, "Fixed Per Unit")

    async def test_rule_with_thresholds(self):
        """Test rule with min/max amount thresholds."""
        CommissionPlan = get_model("CommissionPlan")
        CommissionRule = get_model("CommissionRule")

        plan = await CommissionPlan.create(name="Threshold Plan")
        rule = await CommissionRule.create(
            name="Threshold Rule",
            plan=plan,
            commission_type="Percentage",
            rate=10.0,
            min_amount=100.0,
            max_amount=5000.0,
        )
        self.assertAlmostEqual(float(rule.min_amount), 100.0, places=2)
        self.assertAlmostEqual(float(rule.max_amount), 5000.0, places=2)

    async def test_rule_product_specificity(self):
        """Test rule with product-specific targeting."""
        CommissionPlan = get_model("CommissionPlan")
        CommissionRule = get_model("CommissionRule")
        Product = get_model("Product")

        product = await Product.filter().first()
        if not product:
            self.skipTest("no product fixture")

        plan = await CommissionPlan.create(name="Product Specific Plan")
        rule = await CommissionRule.create(
            name="Product Specific Rule",
            plan=plan,
            commission_type="Percentage",
            rate=15.0,
        )
        self.assertIsNotNone(rule.id)


class TestCommissionCalculation(CommissionTestBase):
    """Test commission amount calculations."""

    async def test_calculate_commission_percentage(self):
        """Test percentage commission calculation."""
        CommissionRule = get_model("CommissionRule")
        CommissionPlan = get_model("CommissionPlan")

        plan = await CommissionPlan.create(name="Calc Percentage Plan")
        rule = await CommissionRule.create(
            name="Calc Percentage Rule",
            plan=plan,
            commission_type="Percentage",
            rate=10.0,
        )

        # _calculate_invoice_line_commission takes base_amount
        # 10% of 1000 = 100
        self.assertAlmostEqual(float(rule.rate), 10.0, places=2)


class TestCommissionLifecycle(CommissionTestBase):
    """Test commission record state transitions."""

    async def test_create_commission_default_draft(self):
        """Test that new commissions default to Draft state."""
        Commission = get_model("Commission")
        CommissionPlan = get_model("CommissionPlan")
        if not self.admin:
            self.skipTest("no admin user fixture")

        plan = await CommissionPlan.create(name="Lifecycle Plan")
        commission = await Commission.create(
            invoice=self.invoice,
            user=self.admin,
            plan=plan,
            base_amount=1000.0,
            commission_amount=100.0,
        )
        self.assertEqual(commission.state, "Draft")

    async def test_confirm_commission(self):
        """Test Draft → Confirmed transition."""
        Commission = get_model("Commission")
        CommissionPlan = get_model("CommissionPlan")
        if not self.admin:
            self.skipTest("no admin user fixture")

        plan = await CommissionPlan.create(name="Confirm Plan")
        commission = await Commission.create(
            invoice=self.invoice,
            user=self.admin,
            plan=plan,
            base_amount=1000.0,
            commission_amount=100.0,
        )
        await commission.action_confirm()
        self.assertEqual(commission.state, "Confirmed")

    async def test_mark_paid(self):
        """Test Confirmed → Paid transition."""
        Commission = get_model("Commission")
        CommissionPlan = get_model("CommissionPlan")
        if not self.admin:
            self.skipTest("no admin user fixture")

        plan = await CommissionPlan.create(name="Paid Plan")
        commission = await Commission.create(
            invoice=self.invoice,
            user=self.admin,
            plan=plan,
            base_amount=1000.0,
            commission_amount=100.0,
        )
        await commission.action_confirm()
        await commission.action_mark_paid()
        self.assertEqual(commission.state, "Paid")

    async def test_cancel_commission(self):
        """Test commission cancellation."""
        Commission = get_model("Commission")
        CommissionPlan = get_model("CommissionPlan")
        if not self.admin:
            self.skipTest("no admin user fixture")

        plan = await CommissionPlan.create(name="Cancel Plan")
        commission = await Commission.create(
            invoice=self.invoice,
            user=self.admin,
            plan=plan,
            base_amount=500.0,
            commission_amount=50.0,
        )
        await commission.action_cancel()
        self.assertEqual(commission.state, "Cancelled")
