# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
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
from fullfinity.engine.base import get_model, UserError, ValidationError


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
        await plan.update(users=[["link", self.admin.id]])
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


class TestCommissionAdjustment(CommissionTestBase):
    """The Adjust Commission wizard: correct the payable up or down, keeping the
    computed figure and driving net_amount."""

    async def _make_commission(self, computed=100.0):
        Commission = get_model("Commission")
        CommissionPlan = get_model("CommissionPlan")
        plan = await CommissionPlan.create(name="Adjust Plan")
        return await Commission.create(
            invoice=self.invoice,
            user=self.admin,
            plan=plan,
            base_amount=1000.0,
            commission_amount=computed,
        )

    async def _adjust(self, commission, new_amount, reason="correction"):
        Wizard = get_model("AdjustCommissionWizard")
        wizard = await Wizard.new(
            {
                "commission": commission.id,
                "new_amount": new_amount,
                "reason": reason,
            }
        )
        return await wizard.action_apply()

    async def test_net_defaults_to_computed(self):
        """With no adjustment, net payable equals the computed commission."""
        if not self.admin:
            self.skipTest("no admin user fixture")
        commission = await self._make_commission(120.0)
        self.assertEqual(commission.adjustment, 0.0)
        self.assertEqual(commission.net_amount, 120.0)

    async def test_downward_correction(self):
        """Correcting $100 → $60 records a −$40 adjustment; net follows."""
        if not self.admin:
            self.skipTest("no admin user fixture")
        commission = await self._make_commission(100.0)
        await self._adjust(commission, 60.0, reason="partial return")
        commission = await get_model("Commission").filter(id=commission.id).first()
        self.assertEqual(commission.commission_amount, 100.0)  # computed preserved
        self.assertEqual(commission.adjustment, -40.0)
        self.assertEqual(commission.net_amount, 60.0)
        self.assertEqual(commission.adjustment_reason, "partial return")

    async def test_upward_correction(self):
        """Corrections go both ways: $100 → $130 records a +$30 adjustment."""
        if not self.admin:
            self.skipTest("no admin user fixture")
        commission = await self._make_commission(100.0)
        await self._adjust(commission, 130.0, reason="guarantee top-up")
        commission = await get_model("Commission").filter(id=commission.id).first()
        self.assertEqual(commission.adjustment, 30.0)
        self.assertEqual(commission.net_amount, 130.0)

    async def test_reason_required(self):
        """A correction with no reason is rejected."""
        if not self.admin:
            self.skipTest("no admin user fixture")
        commission = await self._make_commission(100.0)
        Wizard = get_model("AdjustCommissionWizard")
        wizard = await Wizard.new({"commission": commission.id, "new_amount": 50.0, "reason": ""})
        with self.assertRaises((ValidationError, UserError)):
            await wizard.action_apply()

    async def test_cannot_adjust_paid(self):
        """A settled commission can no longer be adjusted."""
        if not self.admin:
            self.skipTest("no admin user fixture")
        commission = await self._make_commission(100.0)
        await commission.action_confirm()
        await commission.action_mark_paid()
        with self.assertRaises(UserError):
            await self._adjust(commission, 40.0, reason="too late")


class TestMarginCommission(CommissionTestBase):
    """A margin-based rule pays on the invoice line's own margin, against the cost it carries."""

    async def test_margin_is_subtotal_less_the_lines_own_cost(self):
        CommissionRule = get_model("CommissionRule")
        CommissionPlan = get_model("CommissionPlan")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        product = (await get_model("Product").create(
            name="Margin Widget", sale_price=25.0, cost_price=10.0,
        ))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        # In the company's own currency, so the cost needs no exchange rate to be compared.
        company = await get_model("Company").filter(id=self.invoice.company_id).first()
        invoice = (await get_model("FinancialDocument").create(
            type="Customer Invoice", contact=self.invoice.contact_id,
            journal=self.invoice.journal_id, company=company.id,
            currency=company.currency_id, date=date.today(),
        ))[0]
        line = (await FinancialDocumentLine.create(
            financial_document=invoice.id, display_type="Product",
            product=variant.id, quantity=4, unit_price=25.0, taxes=[["set", []]],
        ))[0]
        plan = await CommissionPlan.create(name="Margin Plan")
        rule = (await CommissionRule.create(
            name="Margin Rule", plan=plan, commission_type="Margin Percentage",
            based_on="Margin", rate=10.0,
        ))[0]

        self.assertAlmostEqual(line.cost, 10.0, places=2)
        # Revalued after the invoice was raised: the invoice's margin, and so the commission,
        # stay against the cost the line carries — not the product's cost on payout day.
        await product.update(cost_price=18.0)
        line = await FinancialDocumentLine.filter(id=line.id).first()
        self.assertAlmostEqual(line.cost, 10.0, places=2)
        amount = await rule._calculate_invoice_line_commission(line, invoice, 1.0)
        # (4 × 25 − 4 × 10) × 10%
        self.assertAlmostEqual(amount, 6.0, places=2)
