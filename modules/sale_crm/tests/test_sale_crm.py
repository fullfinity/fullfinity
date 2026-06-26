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
        product = await Product.create(name="CRM Test Product", product_type="Service")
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

        # Recompute the count
        lead = await CrmLead.filter(id=lead.id).first()
        await lead.compute_sale_order_count()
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

        product = await Product.create(name="Total CRM Product", product_type="Service")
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

        # Recompute the total
        lead = await CrmLead.filter(id=lead.id).first()
        await lead.compute_sale_order_total()
        self.assertGreater(float(lead.sale_order_total or 0), 0)
