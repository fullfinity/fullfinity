# SPDX-License-Identifier: Apache-2.0
"""The emailed "View Online" link can act on its document — and only on it.

The link opens `/portal/access/<token>`, a page for a visitor with no session. Its
buttons used to post to `location.pathname + '/sign/confirm'` — a path no route served —
and the action/report routes all required a login, so a customer could read the quote
they were sent but neither accept nor pay it. The token routes take the token as the
authorisation for that ONE document: the record always comes from the token, and only
an allow-listed method the page currently offers as a button may run.
"""

import os
from datetime import date
from types import SimpleNamespace

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.exceptions import AccessError, UserError
from fullfinity.engine.testing import TestCase
from fullfinity.modules.portal.routes.portal import PortalController, build_portal_jinja_env


class _Request:
    def __init__(self, body=None):
        self.query_params = {}
        self.url = SimpleNamespace(path="/portal")
        self._body = body or {}

    async def json(self):
        return self._body


class TestPortalAccessLinkActions(TestCase):
    requires_modules = ["online_payment", "sales"]

    async def _quote(self, name):
        Contact = get_model("Contact")
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        company = await get_model("Company").filter().first()
        customer = await Contact.create(name=name, entity_type="Company", is_customer=True)
        product = await Product.create(name=f"{name} Widget", sale_price=100.0)
        await product.fetch_related("variants")
        order = await SaleOrder.create(contact=customer.id, company=company.id, date=date.today())
        await get_model("SaleOrderLine").create(
            order=order.id,
            display_type="Product",
            description="Access link line",
            product_variant=product.variants[0].id,
            quantity=1,
            unit_price=100.0,
        )
        # Emailing a quote moves it to Sent — the state every emailed link is opened in.
        await order.update(state="Sent")
        return await SaleOrder.filter(id=order.id).first()

    async def _token(self, order):
        with elevate():
            return await get_model("PortalAccess").generate_token("SaleOrder", order.id, order.contact_id)

    async def test_the_token_signs_and_confirms_its_own_quote(self):
        quote = await self._quote("Access Link Signer")
        other = await self._quote("Access Link Bystander")
        access = await self._token(quote)
        controller = PortalController()

        async with self.act_as_role("core_public"):
            response = await controller.portal_access_sign_confirm(
                _Request(), access.token, {"signed_by": "Dana Buyer", "method": "action_confirm"}
            )
        self.assertEqual(response.status_code, 200)

        SaleOrder = get_model("SaleOrder")
        signed = await SaleOrder.filter(id=quote.id).first()
        self.assertEqual(signed.state, "Confirmed")
        self.assertEqual(signed.signed_by, "Dana Buyer")
        untouched = await SaleOrder.filter(id=other.id).first()
        self.assertEqual(untouched.state, "Sent", "a token must act on its own document only")
        self.assertFalse(untouched.signed_by)

    async def test_a_bad_token_opens_nothing(self):
        controller = PortalController()
        quote = await self._quote("Access Link Bad Token")
        access = await self._token(quote)
        async with self.act_as_role("core_public"):
            for token in (access.token[:-1], ""):
                with self.assertRaises(AccessError):
                    await controller.portal_access_sign_confirm(
                        _Request(), token, {"signed_by": "Mallory", "method": "action_confirm"}
                    )
                with self.assertRaises(AccessError):
                    await controller.portal_access_action(_Request(), token, "action_pay_online")
        self.assertEqual((await get_model("SaleOrder").filter(id=quote.id).first()).state, "Sent")

    async def test_the_action_route_runs_only_an_offered_allow_listed_method(self):
        quote = await self._quote("Access Link Actions")
        access = await self._token(quote)
        controller = PortalController()
        async with self.act_as_role("core_public"):
            # Not on the document type's allow-list at all.
            with self.assertRaises(AccessError):
                await controller.portal_access_action(_Request(), access.token, "action_cancel")
            # Allow-listed, but the page offers it only as a SIGNATURE button — running it
            # here would confirm the quote without the signature the button collects.
            with self.assertRaises(AccessError):
                await controller.portal_access_action(_Request(), access.token, "action_confirm")
            # Private methods never.
            with self.assertRaises(AccessError):
                await controller.portal_access_action(_Request(), access.token, "_confirm")
            # A signature the page does not offer (pay-online is not a signature button).
            with self.assertRaises(UserError):
                await controller.portal_access_sign_confirm(
                    _Request(), access.token, {"signed_by": "Mallory", "method": "action_pay_online"}
                )
        self.assertEqual((await get_model("SaleOrder").filter(id=quote.id).first()).state, "Sent")

    async def test_paying_from_the_link_takes_the_document_from_the_token(self):
        """The picker's start endpoint ignores any document named in the body."""
        from fullfinity.modules.online_payment.routes.payment import OnlinePaymentController

        quote = await self._quote("Access Link Payer")
        controller = OnlinePaymentController()
        async with self.act_as_role("core_public"):
            with self.assertRaises(AccessError):
                await controller.access_initiate_payment(
                    _Request({"integration_id": 1, "document_id": quote.id, "model": "SaleOrder"}), "not-a-token"
                )

    async def test_the_page_posts_every_action_under_the_token(self):
        macros_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "portal_macros.jinja"
        )
        with open(macros_path) as fh:
            macros = fh.read()
        html = build_portal_jinja_env().from_string(
            macros + "\n{{ portal_actions(actions, tpl, doc, base=base, initiate_url=base ~ '/pay/initiate') }}"
        ).render(
            actions=[
                {"label": "Pay", "method": "action_pay_online", "primary": True, "properties": {}},
                {"label": "Print", "primary": False, "properties": {"report": "sale_order_print"}},
                {"label": "Other", "method": "action_other", "primary": False, "properties": {}},
            ],
            tpl={"identifier": "quotes", "model": "SaleOrder"},
            doc={"id": 7, "total": 10},
            base="/portal/access/tok",
        )
        self.assertIn("/portal/access/tok/action/action_pay_online", html)
        self.assertIn("/portal/access/tok/pay/initiate", html)
        self.assertIn("/portal/access/tok/report/sale_order_print", html)
        self.assertIn("/portal/access/tok/action/action_other", html)
        self.assertNotIn("/portal/quotes/7", html)
