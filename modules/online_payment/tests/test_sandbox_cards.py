# SPDX-License-Identifier: Apache-2.0
"""The sandbox gateway saves cards — so a subscription can be bought, renewed and dunned with no
real gateway behind it.

Every card-saving flow (the public checkout's card step, a portal "update card") refused the
sandbox, because it could not store a method for the next period's charge. So on a demo or test
database nobody could buy a plan at all — the purchase path was reachable only with a real
gateway's credentials. The sandbox now answers the same hooks a tokenizing gateway does, through
a stand-in for the hosted setup page, and its outcomes are the ones a real gateway can hand back.

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k test_sandbox_cards
"""

import uuid
from urllib.parse import parse_qs, urlparse

from fullfinity.engine.base import UserError, get_model

from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class _Request:
    query_params = {}


def _controller():
    from fullfinity.modules.online_payment.routes.payment import OnlinePaymentController

    return OnlinePaymentController()


class TestSandboxSavesCards(OnlinePaymentTestBase):
    async def _sandbox(self, mode="Test"):
        integration = await get_model("Integration").create(
            name=f"Sandbox Gateway {uuid.uuid4().hex[:6]}",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        )
        await integration.update(integration_mode=mode, payment_integration_type="Redirect",
                                 payment_display_name="Sandbox Card", is_sandbox=True)
        return integration

    async def _card_step(self, integration, outcome):
        """Open the card step for a purpose, press `outcome` on the sandbox page, and return
        what the gateway's return brings back (the session reference) — or None on cancel."""
        purpose = f"subscription:{uuid.uuid4().hex[:6]}"
        session = await integration.open_card_setup(
            purpose, self.customer, self.company,
            return_url="/start/complete?subscription=1", cancel_url="/start?plan=standard")
        reference = session["reference"]
        path = urlparse(session["redirect_url"]).path
        self.assertEqual(path, f"/online_payment/sandbox/setup/{reference}")

        page = await _controller().sandbox_card_setup(_Request(), reference)
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"/online_payment/sandbox/setup/{reference}/{outcome}", page.body.decode())

        back = await _controller().sandbox_card_setup_outcome(_Request(), reference, outcome)
        self.assertEqual(back.status_code, 303)
        location = back.headers["location"]
        if outcome == "cancelled":
            self.assertEqual(location, "/start?plan=standard")
            return purpose, None
        self.assertTrue(location.startswith("/start/complete?subscription=1&"))
        self.assertEqual(parse_qs(urlparse(location).query)["session_id"], [reference])
        return purpose, reference

    async def test_the_sandbox_can_store_a_card(self):
        self.assertTrue(await (await self._sandbox()).supports_tokenization())

    async def test_a_saved_card_becomes_a_token_that_pays(self):
        integration = await self._sandbox()
        purpose, reference = await self._card_step(integration, "saved")
        token = await integration.complete_card_setup(purpose, reference, self.customer, self.company)
        self.assertIsNotNone(token)
        self.assertEqual(token.contact_id, self.customer.id)
        self.assertEqual(token.payment_method_details["last4"], "4242")

        txn = await token.charge(25.0, currency=self.usd)
        self.assertEqual(txn.state, "Captured")

    async def test_a_card_that_declines_later_saves_and_then_fails_its_charge(self):
        """The renewal that goes to dunning — reachable without a real gateway's test cards."""
        integration = await self._sandbox()
        purpose, reference = await self._card_step(integration, "saved_declining")
        token = await integration.complete_card_setup(purpose, reference, self.customer, self.company)
        self.assertIsNotNone(token)

        txn = await token.charge(25.0, currency=self.usd)
        self.assertEqual(txn.state, "Failed")
        self.assertEqual(txn.error_message, "Your card was declined.")

    async def test_a_declined_card_saves_nothing(self):
        integration = await self._sandbox()
        purpose, reference = await self._card_step(integration, "declined")
        self.assertIsNone(
            await integration.complete_card_setup(purpose, reference, self.customer, self.company))

    async def test_cancelling_returns_to_where_the_customer_came_from(self):
        await self._card_step(await self._sandbox(), "cancelled")

    async def test_the_page_answers_once(self):
        """Pressing back and choosing again must not turn a declined card into a saved one."""
        integration = await self._sandbox()
        purpose, reference = await self._card_step(integration, "declined")
        again = await _controller().sandbox_card_setup_outcome(_Request(), reference, "saved")
        self.assertEqual(again.status_code, 404)
        self.assertEqual((await _controller().sandbox_card_setup(_Request(), reference)).status_code, 404)
        self.assertIsNone(
            await integration.complete_card_setup(purpose, reference, self.customer, self.company))

    async def test_an_unknown_session_or_outcome_is_not_found(self):
        controller = _controller()
        self.assertEqual((await controller.sandbox_card_setup(_Request(), "SANDBOX-SETUP-nope")).status_code, 404)
        integration = await self._sandbox()
        session = await integration.create_setup_session(
            self.customer, self.company, return_url="/r")
        response = await controller.sandbox_card_setup_outcome(_Request(), session["reference"], "free")
        self.assertEqual(response.status_code, 404)

    async def test_the_sandbox_never_stands_in_for_a_live_gateway(self):
        integration = await self._sandbox(mode="Live")
        with self.assertRaises(UserError):
            await integration.create_setup_session(self.customer, self.company, return_url="/r")
