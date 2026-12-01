# SPDX-License-Identifier: Apache-2.0
"""A shop order's confirmation PDF carries the order's real number.

A checkout creates the order and confirms it in one request, and the confirmation email goes
out from that same request. Numbers are taken at the end of the transaction, so while it runs
the order holds a PLACEHOLDER. The email's subject and body are text, which the numbering
rewrites at commit; a PDF rendered then is bytes, which nothing can rewrite — so it went out
naming the order "⧗…". The PDF is now rendered when the email is delivered, after the commit.

Run: ./fullfinity-server -c config.yaml test --module ecommerce -k test_order_confirmation_pdf_number
"""
from unittest import mock

from fullfinity.engine.base import get_model
from fullfinity.engine.numbering import MARK, take_owed_numbers
from fullfinity.engine.testing import TestCase


class TestOrderConfirmationPdfNumber(TestCase):
    async def setUp(self):
        await super().setUp()
        self.contact = (await get_model("Contact").create(
            name="PDF Number Shopper", email="pdf_number@example.com", entity_type="Person"))[0]
        product = (await get_model("Product").create(
            name="PDF Number Product", sale_price=40.0, track_inventory=False))[0]
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()
        # As a request runs: a number asked for is a placeholder until the transaction ends.
        self.env.defer_numbering = True

    async def tearDown(self):
        self.env.defer_numbering = False
        await super().tearDown()

    async def test_the_pdf_is_rendered_after_the_order_is_numbered(self):
        SaleOrder = get_model("SaleOrder")
        order = (await SaleOrder.create(contact=self.contact.id, origin="Ecommerce"))[0]
        await get_model("SaleOrderLine").create(
            order=order.id, product_variant=self.variant.id, quantity=1, unit_price=40.0,
            description="PDF Number Product")

        rendered_for = []

        async def fake_pdf(report_id, model, instance_ids, **kwargs):
            # What the PDF would print: the order's number at the moment it is rendered.
            rendered_for.append((await SaleOrder.filter(id=instance_ids[0]).first()).name)
            return b"%PDF-1.4 stub", "order.pdf", "application/pdf"

        with mock.patch("fullfinity.engine.reports.generate_pdf_bytes", fake_pdf):
            await order.action_confirm()
            self.assertEqual(rendered_for, [], "the PDF was rendered inside the transaction, "
                             "before the order had its number")
            await take_owed_numbers(self.env)   # the end of the request

            email = await get_model("Message").filter(
                model="SaleOrder", document=order.id, delivery_channel="Email").first()
            self.assertIsNotNone(email, "no confirmation email was queued")
            self.assertTrue(email.attach_report_id, "the email does not say which report to attach")

            with mock.patch.object(get_model("OutgoingMailServer"), "_send_email_direct",
                                   mock.AsyncMock(return_value={})):
                await email.send_now()

        number = (await SaleOrder.filter(id=order.id).first()).name
        self.assertNotIn(MARK, number)
        self.assertEqual(rendered_for, [number], "the PDF must name the order by its real number")
        email = await get_model("Message").filter(id=email.id).prefetch_related("attachments").first()
        self.assertEqual(len(email.attachments), 1)
        self.assertIsNone(email.attach_report_id, "a retried delivery would render a second PDF")
