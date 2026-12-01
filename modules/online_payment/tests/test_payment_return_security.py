# SPDX-License-Identifier: Apache-2.0
"""What the payer's browser can and cannot do to a payment attempt.

Every one of these was possible with nothing but a transaction reference — which is printed
on payment memos and exports:

  * a genuine $1 gateway payment, replayed onto a $5,000 attempt's return, booked $5,000;
  * `/cancel` (or a failing `/return`) moved a CAPTURED attempt to Cancelled/Failed and
    reversed its posted Payment;
  * `return_path` of `//evil.example` passed a leading-"/" check and redirected off-site;
  * a payment link opened with its code alone; opening it recorded a new attempt every GET;
  * the sandbox bank-link page wrote the `mode` query parameter into its markup verbatim;
  * `/initiate` took any amount and `/select` any (gateway, method) the caller named.

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k test_payment_return_security
"""

import uuid
from unittest.mock import patch

from fullfinity.engine.base import UserError, ValidationError, get_model

# Only the fixture base and the request stand-in: importing a test CLASS here would run
# its tests a second time under this module.
from fullfinity.modules.online_payment.tests.test_online_payment import (
    OnlinePaymentTestBase,
    _CheckoutRequest,
)


class _Request:
    def __init__(self, params=None, body=None):
        self.query_params = dict(params or {})
        self._body = body or {}

    async def json(self):
        return self._body


def _controller():
    from fullfinity.modules.online_payment.routes.payment import OnlinePaymentController

    return OnlinePaymentController()


class TestReturnIsVerified(OnlinePaymentTestBase):
    """A gateway's answer is recorded only when it is THIS attempt's money."""

    async def _attempt(self, amount=5000.0, gateway_reference="cs_this_attempt"):
        invoice = await self.create_posted_invoice(amount=amount)
        txn = await get_model("PaymentTransaction").create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=amount, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending", gateway_reference=gateway_reference,
        )
        return txn[0]

    async def _return(self, txn, answer):
        Integration = get_model("Integration")

        async def gateway(self, params, transaction):
            return dict(answer)

        with patch.object(Integration, "process_return", gateway):
            await _controller().payment_return(
                _Request({"txn": txn.reference, "checkout_token": txn.checkout_token})
            )
        return await get_model("PaymentTransaction").filter(id=txn.id).first()

    async def test_a_one_dollar_payment_is_not_booked_against_a_large_attempt(self):
        txn = await self._attempt()
        after = await self._return(txn, {
            "status": "captured", "gateway_reference": "pi_someone_elses",
            "amount": 1.0, "currency": "USD", "gateway_object": "cs_this_attempt",
        })
        self.assertEqual(after.state, "Pending", "a $1 payment was booked as $5,000")
        self.assertFalse(after.payment_id)

    async def test_another_attempts_gateway_payment_is_not_bound_here(self):
        txn = await self._attempt()
        after = await self._return(txn, {
            "status": "captured", "gateway_reference": "pi_other",
            "amount": 5000.0, "currency": "USD",
            "gateway_object": "cs_other_attempt", "merchant_reference": "TXN-OTHER",
        })
        self.assertEqual(after.state, "Pending")

    async def test_a_gateway_id_already_recorded_elsewhere_is_refused(self):
        await self._attempt(gateway_reference="pi_already_used")
        txn = await self._attempt()
        after = await self._return(txn, {
            "status": "captured", "gateway_reference": "pi_already_used",
            "amount": 5000.0, "currency": "USD", "gateway_object": "cs_this_attempt",
        })
        self.assertEqual(after.state, "Pending")

    async def test_a_wrong_currency_is_refused(self):
        txn = await self._attempt()
        after = await self._return(txn, {
            "status": "captured", "gateway_reference": "pi_x1",
            "amount": 5000.0, "currency": "EUR", "gateway_object": "cs_this_attempt",
        })
        self.assertEqual(after.state, "Pending")

    async def test_a_matching_payment_is_booked(self):
        txn = await self._attempt()
        after = await self._return(txn, {
            "status": "captured", "gateway_reference": "pi_this_attempt",
            "amount": 5000.0, "currency": "usd", "merchant_reference": txn.reference,
        })
        self.assertEqual(after.state, "Captured")
        self.assertTrue(after.payment_id)

    async def test_a_return_without_the_attempts_secret_does_nothing(self):
        txn = await self._attempt()
        Integration = get_model("Integration")

        async def gateway(self, params, transaction):
            return {"status": "captured", "gateway_reference": "pi_q", "amount": 5000.0,
                    "currency": "USD", "merchant_reference": transaction.reference}

        with patch.object(Integration, "process_return", gateway):
            response = await _controller().payment_return(_Request({"txn": txn.reference}))
        self.assertEqual(response.status_code, 404)
        after = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(after.state, "Pending")


class TestBrowserCannotUndoAPayment(OnlinePaymentTestBase):
    """A browser leg may abandon an attempt in flight; it never reverses a confirmed one."""

    async def _captured(self):
        invoice = await self.create_posted_invoice(amount=300.0)
        txn = await get_model("PaymentTransaction").create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=300.0, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending", gateway_reference="gw_undo",
        )
        txn = txn[0]
        await txn.process_gateway_response(status="captured", gateway_reference="gw_undo")
        return await get_model("PaymentTransaction").filter(id=txn.id).first()

    async def test_cancel_with_only_the_reference_does_nothing(self):
        invoice = await self.create_posted_invoice(amount=120.0)
        txn = await get_model("PaymentTransaction").create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=120.0, currency=self.usd.id, company=self.company.id, state="Pending",
        )
        await _controller().payment_cancel(_Request({"txn": txn[0].reference}))
        after = await get_model("PaymentTransaction").filter(id=txn[0].id).first()
        self.assertEqual(after.state, "Pending")

    async def test_cancel_cannot_reverse_a_captured_payment(self):
        txn = await self._captured()
        await _controller().payment_cancel(
            _Request({"txn": txn.reference, "checkout_token": txn.checkout_token})
        )
        after = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(after.state, "Captured")
        payment = await get_model("Payment").filter(id=after.payment_id).first()
        self.assertNotEqual(payment.state, "Cancelled")

    async def test_a_failing_return_cannot_fail_a_captured_payment(self):
        txn = await self._captured()
        Integration = get_model("Integration")

        async def boom(self, params, transaction):
            raise UserError("the gateway said no")

        with patch.object(Integration, "process_return", boom):
            await _controller().payment_return(
                _Request({"txn": txn.reference, "checkout_token": txn.checkout_token})
            )
        after = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(after.state, "Captured")

    async def test_cancel_with_the_secret_abandons_an_attempt_in_flight(self):
        invoice = await self.create_posted_invoice(amount=120.0)
        txn = (await get_model("PaymentTransaction").create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=120.0, currency=self.usd.id, company=self.company.id, state="Pending",
        ))[0]
        await _controller().payment_cancel(
            _Request({"txn": txn.reference, "checkout_token": txn.checkout_token})
        )
        after = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(after.state, "Cancelled")

    async def test_gateway_return_urls_carry_the_attempts_secret(self):
        """The secret has to reach the return endpoint through the gateway's redirect."""
        invoice = await self.create_posted_invoice(amount=80.0)
        txn = (await get_model("PaymentTransaction").create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=80.0, currency=self.usd.id, company=self.company.id,
        ))[0]
        Integration = get_model("Integration")

        async def session(self, transaction, integration_type="Redirect"):
            return {"redirect_url": "https://gateway.example/pay"}

        with patch.object(Integration, "create_payment_session", session):
            await txn.initiate_payment(
                return_url="https://shop.example/api/online_payment/return",
                cancel_url="https://shop.example/api/online_payment/cancel",
            )
        self.assertIn(f"checkout_token={txn.checkout_token}", txn.return_url)
        self.assertIn(f"checkout_token={txn.checkout_token}", txn.cancel_url)


class TestReturnPathStaysOnSite(OnlinePaymentTestBase):

    async def test_off_site_return_paths_are_refused(self):
        PaymentTransaction = get_model("PaymentTransaction")
        for hostile in ("//evil.example/x", "/\\evil.example", "https://evil.example/",
                        "evil.example", "/ok\r\nLocation: //evil"):
            self.assertIsNone(PaymentTransaction.safe_return_path(hostile), hostile)
            with self.assertRaises(ValidationError):
                await PaymentTransaction.create(
                    integration=self.integration_enabled.id, amount=10.0,
                    currency=self.usd.id, company=self.company.id, return_path=hostile,
                )
        self.assertEqual(
            PaymentTransaction.safe_return_path("/portal/invoices/4?x=1"), "/portal/invoices/4?x=1"
        )


class TestPaymentLinkAccess(OnlinePaymentTestBase):
    """Link, picker and sandbox rules, driven through the real route handlers (with the
    web/theme shell stubbed, as TestCheckoutPage does)."""

    def _make_controller(self):
        from fullfinity.modules.core.routes.web import DynamicPage

        controller = _controller()

        async def _shell(request, path, name):
            return DynamicPage(name), {}, {}

        async def _render_page(page, blocks, render_context):
            return "\n".join(blocks)

        async def _build_response(request, html_content, request_context):
            return html_content

        controller._checkout_shell = _shell
        controller._render_page = _render_page
        controller._build_response = _build_response
        return controller

    async def _make_attempt(self, integration=None, **overrides):
        invoice = await self.create_posted_invoice(amount=250.0)
        values = {
            "integration": (integration or self.integration_enabled).id,
            "financial_document": invoice.id,
            "amount": 250.0,
            "currency": self.usd.id,
            "company": self.company.id,
            "contact": self.customer.id,
            "return_path": f"/app/invoicing_menu/invoice_action/{invoice.id}",
        }
        values.update(overrides)
        txn = await get_model("PaymentTransaction").create(**values)
        return txn[0], invoice

    async def _sandbox_integration(self):
        integration = await get_model("Integration").create(
            name=f"Sandbox Gateway {uuid.uuid4().hex[:6]}",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        )
        await integration.update(
            integration_mode="Test",
            payment_integration_type="Redirect",
            payment_display_name="Sandbox Card",
            is_sandbox=True,
        )
        return integration

    async def _link(self, amount=400.0):
        PaymentLink = get_model("PaymentLink")
        invoice = await self.create_posted_invoice(amount=amount)
        link = await PaymentLink.create_for_document(invoice, amount=amount)
        return link[0]

    async def test_a_link_cannot_be_found_by_its_code_alone(self):
        link = await self._link()
        PaymentLink = get_model("PaymentLink")
        self.assertIsNone(await PaymentLink.find_by_code(link.code, None))
        self.assertIsNone(await PaymentLink.find_by_code(link.code, ""))
        self.assertIsNotNone(await PaymentLink.find_by_code(link.code, link.access_token))

    async def test_reopening_a_link_does_not_record_another_attempt(self):
        link = await self._link()
        controller = self._make_controller()
        await controller.pay_by_link(_CheckoutRequest(token=link.access_token), link.code)
        await controller.pay_by_link(_CheckoutRequest(token=link.access_token), link.code)
        count = await get_model("PaymentTransaction").filter(payment_link=link.id).count()
        self.assertEqual(count, 1, "every GET of the link recorded a new attempt")

    async def test_the_sandbox_bank_page_does_not_echo_its_mode(self):
        integration = await self._sandbox_integration()
        txn, _ = await self._make_attempt(integration=integration, state="Pending")
        controller = self._make_controller()
        response = await controller.sandbox_ach_link(
            _Request({"mode": '"><script>alert(1)</script>', "checkout_token": txn.checkout_token}),
            txn.reference,
        )
        self.assertNotIn("<script>alert(1)</script>", response.body.decode())

    async def test_select_refuses_a_method_that_was_not_offered(self):
        txn, _ = await self._make_attempt(payer_chooses_method=True)
        controller = self._make_controller()
        request = _CheckoutRequest(token=txn.checkout_token)
        request.json_body = {"integration_id": self.integration_enabled.id, "method_type": "Free Money"}
        response = await controller.checkout_select(request, txn.reference)
        self.assertEqual(response.status_code, 400)
        after = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertNotEqual(after.payment_method_type, "Free Money")

    async def test_initiate_refuses_more_than_the_invoice_owes(self):
        invoice = await self.create_posted_invoice(amount=200.0)
        with self.assertRaises(UserError):
            await _controller().initiate_payment(_Request(body={
                "integration_id": self.integration_enabled.id,
                "method_type": "Card",
                "document_id": invoice.id,
                "model": "FinancialDocument",
                "amount": 999999.0,
            }))
        count = await get_model("PaymentTransaction").filter(financial_document=invoice.id).count()
        self.assertEqual(count, 0)
