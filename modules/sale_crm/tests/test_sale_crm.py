# SPDX-License-Identifier: Apache-2.0
"""
Tests for Sale-CRM bridging module.

Tests that confirming a sale order linked to a CRM lead marks the opportunity as won,
that sale_order_count and sale_order_total are computed correctly, and that
action_create_quotation creates a properly linked quote.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module sale_crm
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestSaleCrmIntegration(TestCase):
    """Test CRM opportunity ↔ sale order integration."""

    async def test_confirm_order_marks_opportunity_won(self):
        """Test that confirming a SO linked to a lead calls action_mark_won."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        CrmLead = get_model("CrmLead")
        CrmStage = get_model("CrmStage")
        Contact = get_model("Contact")
        Product = get_model("Product")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        won_stage = await CrmStage.filter(is_won=True).first()
        if not won_stage:
            self.skipTest("no won CRM stage fixture")

        contact = await Contact.create(name="CRM Integration Customer")
        lead = await CrmLead.create(
            name="Test Opportunity",
            type="Opportunity",
            contact=contact.id,
        )

        order = await SaleOrder.create(
            contact=contact.id,
            opportunity=lead.id,
            pricelist=pricelist.id,
        )

        # Need at least one line to confirm
        product = await Product.create(name="CRM Test Product", track_inventory=False)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="CRM Test Product",
            product_variant=variant.id,
            quantity=1,
            unit_price=1000.0,
        )

        await order.action_confirm()

        # Lead should now be marked as won
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertEqual(lead.probability, 100)

        await lead.fetch_related("stage")
        if lead.stage:
            self.assertTrue(lead.stage.is_won)

    async def test_lead_sale_order_count_computed(self):
        """Test that sale_order_count reflects linked orders."""
        SaleOrder = get_model("SaleOrder")
        CrmLead = get_model("CrmLead")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        contact = await Contact.create(name="Count Lead Customer")
        lead = await CrmLead.create(
            name="Count Test Opportunity",
            type="Opportunity",
            contact=contact.id,
        )

        # Create a quote linked to the lead
        await SaleOrder.create(
            contact=contact.id,
            opportunity=lead.id,
            pricelist=pricelist.id,
        )

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertGreaterEqual(lead.sale_order_count, 1)

    async def test_create_quotation_from_lead(self):
        """Test that action_create_quotation creates a SO with the lead link."""
        SaleOrder = get_model("SaleOrder")
        CrmLead = get_model("CrmLead")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        # Ensure a pricelist exists so SaleOrder default can find one
        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency.id)

        contact = await Contact.create(name="Quotation Lead Customer")
        lead = await CrmLead.create(
            name="Quote From Lead",
            type="Opportunity",
            contact=contact.id,
        )

        await lead.action_create_quotation()

        # A sale order should be linked to this opportunity
        orders = await SaleOrder.filter(opportunity=lead.id).all()
        self.assertGreaterEqual(len(orders), 1)
        self.assertEqual(orders[0].state, "Quote")

    async def test_view_sale_orders_lists_quotations(self):
        """The Quotations smart button must list quotes, not only Confirmed/Done orders.

        Regression: it targeted the Orders action (hard-filtered to Confirmed/Done) while
        `sale_order_count` counts every state — so a fresh quotation showed "no records"
        under a button reading "1 Quotation". The action must scope to the opportunity
        without excluding Quote/Sent orders.
        """
        SaleOrder = get_model("SaleOrder")
        CrmLead = get_model("CrmLead")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        contact = await Contact.create(name="View Orders Customer")
        lead = await CrmLead.create(
            name="View Orders Opportunity",
            type="Opportunity",
            contact=contact.id,
        )
        # A brand-new quotation (state=Quote) — the case the button previously hid.
        await SaleOrder.create(
            contact=contact.id,
            opportunity=lead.id,
            pricelist=pricelist.id,
        )

        action = await lead.action_view_sale_orders()
        gf = action.get("global_filter") or ""
        self.assertIn(f"opportunity__eq={lead.id}", gf)
        # The old bug ANDed in Q(state__in=['Confirmed','Done']); it must be gone.
        self.assertNotIn("Confirmed", gf)

    async def test_create_quotation_requires_opportunity_type(self):
        """Test that action_create_quotation fails on a Lead (must be Opportunity)."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Lead Not Opportunity",
            type="Lead",
        )

        with self.assertRaises(UserError):
            await lead.action_create_quotation()

    async def test_sale_order_total_computed(self):
        """Test that sale_order_total sums confirmed/done order totals."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        CrmLead = get_model("CrmLead")
        Contact = get_model("Contact")
        Product = get_model("Product")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        contact = await Contact.create(name="Total Lead Customer")
        lead = await CrmLead.create(
            name="Total Test Opportunity",
            type="Opportunity",
            contact=contact.id,
        )

        product = await Product.create(name="Total CRM Product", track_inventory=False)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        order = await SaleOrder.create(
            contact=contact.id,
            opportunity=lead.id,
            pricelist=pricelist.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Total CRM Product",
            product_variant=variant.id,
            quantity=2,
            unit_price=500.0,
        )

        await order.action_confirm()

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        lead = await CrmLead.filter(id=lead.id).first()
        self.assertGreater(float(lead.sale_order_total or 0), 0)


class TestQuotationCustomerWizard(TestCase):
    """The "new customer" branch: what the wizard actually writes.

    The one email typed into the wizard is the customer's primary contact address, so it
    lands on the company as well as on the contact person. Keeping it only on the person
    left the company unemailable: a quotation raised against it answered "No email
    recipients found" while the address sat one record away.
    """

    async def _wizard(self, **vals):
        CrmLead = get_model("CrmLead")
        Wizard = get_model("QuotationCustomerWizard")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        if not await Pricelist.filter(active=True).first():
            await Pricelist.create(name="Default", currency=(await Currency.filter().first()).id)

        lead = await CrmLead.create(name="Wizard Opportunity", type="Opportunity")
        payload = {"opportunity": lead[0].id, "customer_mode": "Create New Customer"}
        payload.update(vals)
        return lead[0], await Wizard.new(payload)

    async def test_company_and_person_both_carry_the_email(self):
        Contact = get_model("Contact")
        _lead, wizard = await self._wizard(
            company_name="Wizard Corp", contact_name="Wizard Buyer", email="buyer@wizard.example"
        )

        await wizard.action_confirm()

        company = await Contact.filter(name="Wizard Corp").first()
        person = await Contact.filter(name="Wizard Buyer").first()
        self.assertEqual(company.email, "buyer@wizard.example")
        self.assertEqual(person.email, "buyer@wizard.example")
        self.assertEqual(person.parent_id, company.id)

    async def test_a_quotation_to_that_company_has_somewhere_to_send(self):
        """The end the user feels: the company resolves to a recipient on its own."""
        Contact = get_model("Contact")
        _lead, wizard = await self._wizard(
            company_name="Sendable Wizard Corp", contact_name="Their Buyer", email="ap@wizard.example"
        )

        await wizard.action_confirm()

        company = await Contact.filter(name="Sendable Wizard Corp").first()
        recipient = await company.resolve_mail_recipient()
        self.assertEqual(recipient.email, "ap@wizard.example")
        self.assertEqual(recipient.id, company.id)

    async def test_company_only_still_carries_the_email(self):
        Contact = get_model("Contact")
        _lead, wizard = await self._wizard(company_name="Solo Wizard Corp", email="hello@wizard.example")

        await wizard.action_confirm()

        company = await Contact.filter(name="Solo Wizard Corp").first()
        self.assertEqual(company.email, "hello@wizard.example")


class TestQuotationFromLeadCarriesTheCustomersTerms(TestCase):
    """A quote raised from an opportunity carries the customer's pricelist, payment terms
    and tax rule — the same as one keyed on the order form. It used to carry only what
    the form's customer effect filled in, which a server-side create never runs."""

    async def test_quote_from_an_opportunity(self):
        from fullfinity.engine.base import get_user_company

        company = await get_user_company(None)
        await company.fetch_related("currency")
        terms = await get_model("PaymentTerm").create(name="Lead Customer Terms")
        rule = await get_model("TaxRule").create(name="Lead Customer Rule", company=company.id)
        pricelist = await get_model("Pricelist").create(
            name="Lead Customer List", currency=company.currency.id
        )
        account = await get_model("Contact").create(
            name="Lead Account Ltd",
            entity_type="Company",
            pricelist=pricelist.id,
            customer_payment_terms=terms.id,
            tax_rule=rule.id,
        )
        buyer = await get_model("Contact").create(
            name="Lead Buyer", entity_type="Person", parent=account.id
        )
        lead = await get_model("CrmLead").create(
            name="Terms Opportunity", type="Opportunity", contact=buyer.id
        )

        await lead.action_create_quotation()

        order = await get_model("SaleOrder").filter(opportunity=lead.id).first()
        self.assertEqual(
            (order.pricelist_id, order.payment_terms_id, order.tax_rule_id),
            (pricelist.id, terms.id, rule.id),
        )
