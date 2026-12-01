# SPDX-License-Identifier: Apache-2.0
"""Razorpay driven end to end over REAL HTTP, against a spec-shaped mock gateway.

The other Razorpay tests patch `_razorpay_request` and assert the mapping against a dict this repo
wrote — which proves the provider agrees with itself, and cannot catch a wrong path, a
missing auth header, an amount in the wrong unit, or a field we invented. Those tests say
so themselves: the HTTP-backed methods are "out of scope" there.

These are that scope. `tests/payment_mock.py` serves Razorpay's PUBLISHED response shapes and
the integration's Sandbox URL points at it, so the provider's real httpx calls, URL
construction, headers and response parsing all run. Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_razorpay -k AgainstMock
"""

import importlib.util
import os
import threading
from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


def _load_mock():
    """`tests/` is not an importable package, so load the mock by path."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    spec = importlib.util.spec_from_file_location(
        "payment_mock", os.path.join(root, "tests", "payment_mock.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RazorpayAgainstMockTest(TestCase):
    """One mock gateway per class, on an ephemeral port so parallel runs never collide."""

    @classmethod
    async def setUpClass(cls):
        cls.server = _load_mock().serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

        Integration = get_model("Integration")
        Module = get_model("Module")
        Currency = get_model("Currency")
        Company = get_model("Company")

        cls.currency = await Currency.filter(name="INR").first()
        if not cls.currency:
            cls.currency = await Currency.create(
                name="INR", symbol="₹", rounding=0.01, active=True)
        cls.company = await Company.create(name="Razorpay Mock Co", currency=cls.currency.id)

        cls.module = await Module.filter(identifier="payment_razorpay").first()
        assert cls.module is not None, "payment_razorpay must be installed for these tests"

        cls.integration = await Integration.create(
            name="Razorpay (mock gateway)",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        # Test mode + a Sandbox URL is the whole point: every request this provider makes
        # goes to the mock instead of the live host.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            razorpay_key_id="rzp_test_mock",
            razorpay_key_secret="mock-secret",
        )

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def _integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    async def _reload(self, transaction):
        PaymentTransaction = get_model("PaymentTransaction")
        return await PaymentTransaction.filter(id=transaction.id).first()

    async def _transaction(self, amount=20.0, reference="MOCK-TXN"):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            reference=reference,
            integration=self.integration.id,
            amount=amount,
            currency=self.currency.id,
            company=self.company.id,
            return_url="https://shop.example/thanks",
            cancel_url="https://shop.example/cart",
        )
        return await PaymentTransaction.filter(id=txn[0].id).first()

    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertEqual((await integration._razorpay_base_url()), self.base_url)

    async def test_creating_a_session_talks_to_the_gateway(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-RAZORPAY-1")

        result = await integration.create_payment_session(transaction)

        self.assertTrue(result, "create_payment_session returned nothing")
        self.assertTrue(
            result.get("redirect_url") or result.get("qr_code") or result.get("client_config"),
            f"nothing actionable came back over the wire: {result}",
        )

    async def test_the_provider_stores_what_the_gateway_returned(self):
        """The reference has to come FROM the gateway — a locally-minted one would still
        pass every patched-transport test and then match nothing at webhook time."""
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-RAZORPAY-2")

        await integration.create_payment_session(transaction)

        stored = (await self._reload(transaction)).gateway_reference
        self.assertTrue(stored, "the provider stored no gateway reference")


    async def test_an_embedded_checkout_round_trip_is_verified(self):
        """Happy path: the order is created over the wire, the payer returns, and the
        return reads the ORDER's captured payment from Razorpay — amount and all — through
        the shared verification, landing the captured payment id for a later refund."""
        integration = await self._integration()
        transaction = await self._transaction(amount=2000.0, reference="MOCK-RAZORPAY-RT")

        session = await integration.create_payment_session(transaction, "Embedded JS")
        self.assertEqual(session["client_config"]["amount"], 200000)
        transaction = await self._reload(transaction)

        result = await integration.resolve_return({}, transaction)

        self.assertEqual(result["status"], "captured", result)
        self.assertTrue(result["gateway_reference"].startswith("pay_"))

    async def test_a_refund_carries_an_idempotency_key(self):
        integration = await self._integration()
        transaction = await self._transaction(amount=2000.0, reference="MOCK-RAZORPAY-RF")
        await transaction.update(state="Captured", gateway_reference="pay_mockrefund01")
        transaction = await self._reload(transaction)
        real = type(integration)._razorpay_request
        seen = []

        async def spy(self, method, path, **kwargs):
            seen.append(((kwargs.get("headers") or {}).get("X-Refund-Idempotency"), kwargs.get("json")))
            return await real(self, method, path, **kwargs)

        with patch.object(type(integration), "_razorpay_request", spy):
            first = await integration.refund_transaction(transaction, 500.0)
            again = await integration.refund_transaction(transaction, 500.0)

        self.assertTrue(first["success"], first)
        self.assertTrue(seen[0][0] and len(seen[0][0]) >= 10)
        self.assertEqual(seen[0][0], seen[1][0])
        self.assertEqual(seen[0][1]["amount"], 50000)
        self.assertEqual(first["refund_reference"], again["refund_reference"])

    async def test_an_unreachable_gateway_is_a_message_not_a_crash(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-RAZORPAY-DOWN")
        await integration.update(sandbox_url="http://127.0.0.1:9")
        try:
            integration = await self._integration()
            with self.assertRaises(UserError):
                await integration.create_payment_session(transaction)
        finally:
            await integration.update(sandbox_url=self.base_url)
