# SPDX-License-Identifier: Apache-2.0
"""The "scan to view online" QR printed on a quote/order.

The PDF and the covering email hand the customer the same way in — one magic-link token —
so a customer who filed the paper and one who kept the mail land on the same page, and
revoking access closes both. These pin that invariant, because the two are resolved by
different callers and nothing else would notice them drifting apart.

The report itself reaches the URL through `ReportAction.data_method` rather than a field:
minting the token is a WRITE, so it cannot live in a computed field that every read of a
sale order would trigger.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_report_portal_qr
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.testing import TestCase

BASE_URL = "https://erp.example.com"


class SaleOrderPortalQrTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.customer = await get_model("Contact").create(
            name="QR Test Customer", entity_type="Company", is_customer=True
        )

    async def _quote(self, contact=None):
        return (await get_model("SaleOrder").create(
            contact=contact.id if contact else self.customer.id
        ))[0]

    async def test_a_quote_resolves_a_portal_url_for_the_qr(self):
        order = await self._quote()
        await set_param("base_url", BASE_URL)

        data = await order.report_portal_qr()

        self.assertIn("/portal/access/", data["portal_url"])
        self.assertTrue(
            data["portal_url"].startswith("http"),
            "a phone camera cannot follow a relative link off a sheet of paper",
        )

        # The token handed out is this customer's, on this document.
        access = await get_model("PortalAccess").filter(
            token=data["portal_url"].rsplit("/", 1)[-1]
        ).first()
        self.assertEqual(access.model, "SaleOrder")
        self.assertEqual(access.record_id, order.id)
        self.assertEqual(access.contact_id, self.customer.id)

    async def test_the_printed_qr_and_the_emailed_link_are_the_same_url(self):
        """The invariant the shared helper exists to hold.

        Two tokens for one document would mean revoking the customer's access closes the
        emailed link and silently leaves the printed one live.
        """
        order = await self._quote()
        await set_param("base_url", BASE_URL)

        printed = (await order.report_portal_qr())["portal_url"]

        message = (await get_model("Message").create(
            content="<p>Your quote</p>",
            name="Quote",
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            recipients='["qr@example.com"]',
            send_state="Queued",
            model="SaleOrder",
            document=order.id,
        ))[0]
        emailed = await message._resolve_portal_link()

        self.assertEqual(printed, emailed)

    # No "a quote with no customer prints no QR" test: `contact` is required on SaleOrder,
    # so that state cannot exist here. `document_url` still returns None for a contact-less
    # record — that branch belongs to models whose `contact_field` is optional, and pinning
    # it against a model that forbids it only asserts the ORM's required check.

    async def test_no_base_url_means_no_qr(self):
        """An install with no public URL would print a QR pointing at a relative path —
        unscannable. Nothing is printed instead of a broken code."""
        order = await self._quote()
        await set_param("base_url", "")

        self.assertIsNone((await order.report_portal_qr())["portal_url"])
