# SPDX-License-Identifier: Apache-2.0
"""Payment holds: authorise a card now, capture or release the amount later.

The primitive every "charge on delivery" flow stands on. A transaction with `manual_capture`
asks the gateway only to authorise; `capture` takes all or part of it (the payment), `void`
releases it, and the hourly sweep releases a hold nothing captured a day before the card issuer
would drop it unseen. Exercised through the sandbox gateway, which holds simulated cards.

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k test_payment_holds
"""
import uuid
from datetime import timedelta

from fullfinity.engine.base import UserError, get_model, utc_now

from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class TestPaymentHolds(OnlinePaymentTestBase):
    async def _gateway(self, sandbox=True):
        integration = (await get_model("Integration").create(
            name=f"Gateway {uuid.uuid4().hex[:6]}", integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"), enabled=True,
        ))[0]
        await integration.update(integration_mode="Test", payment_integration_type="Redirect",
                                 is_sandbox=sandbox)
        return integration

    async def _held(self, amount=120.0, integration=None):
        """A hold the gateway confirmed, as the payment return records it."""
        integration = integration or await self._gateway()
        txn = (await get_model("PaymentTransaction").create(
            integration=integration.id, amount=amount, currency=self.usd.id,
            company=self.company.id, contact=self.customer.id, manual_capture=True,
            save_payment_method=True,
        ))[0]
        await txn.initiate_payment(return_url="/r", cancel_url="/c")
        result = await integration.resolve_return({"sandbox_result": "success"}, txn)
        self.assertEqual(result["status"], "authorized")
        await txn.process_gateway_response(status="authorized")
        return txn

    async def test_a_hold_is_authorised_and_stores_the_card(self):
        txn = await self._held()
        self.assertEqual(txn.state, "Authorized")
        self.assertIsNone(txn.payment_id, "a hold recorded a payment")
        self.assertTrue(txn.payment_token_id, "the card was not stored with the hold")
        self.assertTrue(utc_now() + timedelta(days=6) < txn.authorized_until)

    async def test_a_gateway_that_cannot_hold_is_refused_before_the_customer_leaves(self):
        integration = await self._gateway(sandbox=False)
        txn = (await get_model("PaymentTransaction").create(
            integration=integration.id, amount=10.0, currency=self.usd.id,
            company=self.company.id, manual_capture=True))[0]
        with self.assertRaises(UserError):
            await txn.initiate_payment(return_url="/r")
        self.assertEqual(txn.state, "Draft")

    async def test_capture_records_the_payment_once(self):
        txn = await self._held()
        await txn.capture()
        self.assertEqual(txn.state, "Captured")
        self.assertTrue(txn.payment_id)
        payment = txn.payment_id
        await txn.capture()   # already taken: nothing happens twice
        self.assertEqual(txn.payment_id, payment)

    async def test_a_partial_capture_records_what_was_taken(self):
        txn = await self._held(amount=120.0)
        await txn.capture(100.0)
        self.assertEqual(txn.state, "Captured")
        self.assertEqual(float(txn.amount), 100.0)
        with self.assertRaises(UserError):
            await (await self._held(amount=50.0)).capture(60.0)

    async def test_void_releases_and_takes_nothing(self):
        txn = await self._held()
        await txn.void()
        self.assertEqual(txn.state, "Cancelled")
        self.assertIsNone(txn.payment_id)
        with self.assertRaises(UserError):
            await txn.capture()

    async def test_a_late_event_does_not_undo_an_authorisation(self):
        txn = await self._held()
        for stale in ("pending", "failed"):
            await txn.process_gateway_response(status=stale)
            self.assertEqual(txn.state, "Authorized", f"a late '{stale}' moved the hold")

    async def test_the_sweep_releases_only_holds_about_to_lapse(self):
        due = await self._held()
        fresh = await self._held()
        await due.update(authorized_until=utc_now() + timedelta(hours=2))
        released = await get_model("PaymentTransaction").cron_release_expiring_holds()
        self.assertEqual(released, 1)
        await self.run_jobs()
        due = await get_model("PaymentTransaction").filter(id=due.id).first()
        fresh = await get_model("PaymentTransaction").filter(id=fresh.id).first()
        self.assertEqual((due.state, fresh.state), ("Cancelled", "Authorized"))
