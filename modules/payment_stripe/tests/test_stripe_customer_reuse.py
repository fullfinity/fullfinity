# SPDX-License-Identifier: Apache-2.0
"""A payer stays one Stripe customer, however many cards they save (#365).

Saving a card always asked Stripe for a NEW customer, so a payer who saved a second card — for a
second subscription, or to replace an expiring one — ended up split across customers, each holding
part of their cards, payments and tax IDs. Sessions now name the customer the payer's saved
methods already belong to, and ask for a new one only when there is none.

Network-free: `_stripe_request` is replaced, so what is pinned is what we ASK Stripe for.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_stripe -k test_stripe_customer_reuse
"""
from unittest.mock import patch

from fullfinity.engine.base import get_model

from fullfinity.modules.payment_stripe.tests.test_stripe_provider import StripeProviderTestBase


class TestStripeCustomerReuse(StripeProviderTestBase):
    async def setUp(self):
        await super().setUp()
        self.payer = (await get_model("Contact").create(name="Payer", email="payer@example.com"))[0]

    async def _setup_session_asks(self):
        integration = await self.get_integration()
        sent = {}

        async def fake(self, method, path, **kwargs):
            sent.update(kwargs.get("data") or {})
            return {"id": "cs_new", "url": "https://checkout.stripe.test/cs_new"}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            await integration.create_setup_session(self.payer, self.company, "https://hub.test/r")
        return sent

    async def _saved_card(self, customer, state="Active"):
        await get_model("PaymentToken").create(
            display_name="Visa 4242", token_reference=f"pm_{customer}", integration=self.integration.id,
            contact=self.payer.id, company=self.company.id, payment_method_type="card",
            payment_method_details={"stripe_customer": customer}, state=state)

    async def test_a_first_card_makes_a_customer(self):
        sent = await self._setup_session_asks()
        self.assertEqual(sent["customer_creation"], "always")
        self.assertEqual(sent["customer_email"], "payer@example.com")
        self.assertNotIn("customer", sent)

    async def test_a_second_card_joins_the_customer_of_the_first(self):
        await self._saved_card("cus_first")
        sent = await self._setup_session_asks()
        self.assertEqual(sent["customer"], "cus_first")
        # Stripe refuses either beside a named customer.
        self.assertNotIn("customer_creation", sent)
        self.assertNotIn("customer_email", sent)

    async def test_a_removed_card_does_not_name_the_customer(self):
        await self._saved_card("cus_gone", state="Revoked")
        sent = await self._setup_session_asks()
        self.assertNotIn("customer", sent)

    async def test_a_payment_that_saves_its_card_joins_the_payer(self):
        await self._saved_card("cus_first")
        integration = await self.get_integration()
        txn = (await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=10.0, currency=self.usd.id,
            company=self.company.id, contact=self.payer.id, state="Pending",
            save_payment_method=True, return_url="https://hub.test/r",
            cancel_url="https://hub.test/c"))[0]
        sent = {}

        async def fake(self, method, path, **kwargs):
            sent.update(kwargs.get("data") or {})
            return {"id": "cs_pay", "url": "https://checkout.stripe.test/cs_pay"}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            await integration.create_payment_session(txn, "Redirect")
        self.assertEqual(sent["customer"], "cus_first")
        self.assertEqual(sent["payment_intent_data[setup_future_usage]"], "off_session")
        self.assertNotIn("customer_creation", sent)
        self.assertNotIn("customer_email", sent)
