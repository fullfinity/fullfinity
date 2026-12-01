# SPDX-License-Identifier: Apache-2.0
"""A customer pays their invoice online from the portal — as the customer.

Pay Now read the gateways and wrote the payment attempt as whoever pressed it. A portal
customer may do neither, so every customer's Pay Now answered with a server error; the
admin-run payment tests never saw it. Found by the browser journey (tests/journeys).
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestCustomerPaysOnline(TestCase):
    async def setUp(self):
        self.customer = await get_model("Contact").filter(identifier="demo_customer_northwind_traders").first()
        keyboard = await get_model("Product").filter(identifier="demo_product_mech_keyboard").first()
        sandbox = await get_model("Integration").filter(identifier="demo_payment_provider").first()
        if not (self.customer and keyboard and sandbox):
            self.skipTest("the demo customer, product or sandbox gateway is not installed")
        variant = await get_model("ProductVariant").filter(product=keyboard.id).first()
        order = (await get_model("SaleOrder").create(contact=self.customer.id))[0]
        await get_model("SaleOrderLine").create(order=order.id, display_type="Product",
                                                product_variant=variant.id, quantity=1)
        await order.action_confirm()
        wizard = await get_model("CreateInvoiceWizard").new(
            {"order": order.id, "invoice_type": "Regular"}, ctx={"default_order": order.id})
        action = await wizard.action_create_invoice()
        self.invoice = await get_model("FinancialDocument").filter(id=action["record_id"]).get()
        await self.invoice.post()

        group = await get_model("Group").filter(identifier="core_portal").get()
        self.email = "pays_online@test.fullfinity"
        user = (await get_model("User").create(name="Online Payer", email=self.email,
                                               state="Activated", contact=self.customer.id))[0]
        await user.update(groups=[["set", [group.id]]])

    async def test_pay_now_starts_a_payment_for_the_customer(self):
        async with self.act_as_role("core_portal", email=self.email):
            invoice = await get_model("FinancialDocument").filter(id=self.invoice.id).first()
            self.assertIsNotNone(invoice, "the customer cannot see their own invoice")
            result = await invoice.action_pay_online()
        self.assertIn(result.get("type"), ("url", "payment_selection"), result)
