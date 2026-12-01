# SPDX-License-Identifier: Apache-2.0
"""Mollie driven end to end over REAL HTTP, against a spec-shaped mock gateway.

The other Mollie tests patch `_mollie_request` and assert the mapping against a dict this repo
wrote — which proves the provider agrees with itself, and cannot catch a wrong path, a
missing auth header, an amount in the wrong unit, or a field we invented. Those tests say
so themselves: the HTTP-backed methods are "out of scope" there.

These are that scope. `tests/payment_mock.py` serves Mollie's PUBLISHED response shapes and
the integration's Sandbox URL points at it, so the provider's real httpx calls, URL
construction, headers and response parsing all run. Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_mollie -k AgainstMock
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


class MollieAgainstMockTest(TestCase):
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

        cls.currency = await Currency.filter(name="EUR").first()
        if not cls.currency:
            cls.currency = await Currency.create(
                name="EUR", symbol="€", rounding=0.01, active=True)
        cls.company = await Company.create(name="Mollie Mock Co", currency=cls.currency.id)

        cls.module = await Module.filter(identifier="payment_mollie").first()
        assert cls.module is not None, "payment_mollie must be installed for these tests"

        cls.integration = await Integration.create(
            name="Mollie (mock gateway)",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        # Test mode + a Sandbox URL is the whole point: every request this provider makes
        # goes to the mock instead of the live host.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            mollie_api_key="test_mockapikey",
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
        self.assertEqual((await integration._mollie_base_url()), self.base_url)

    async def test_creating_a_session_talks_to_the_gateway(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-MOLLIE-1")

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
        transaction = await self._transaction(reference="MOCK-MOLLIE-2")

        await integration.create_payment_session(transaction)

        stored = (await self._reload(transaction)).gateway_reference
        self.assertTrue(stored, "the provider stored no gateway reference")

    async def test_the_amount_is_sent_as_a_decimal_string(self):
        """Mollie is the odd one out: `{"currency": "EUR", "value": "20.00"}` in the MAJOR
        unit, while Stripe/Square/Adyen/Razorpay take integer minor units. Sending 2000
        here creates a payment a hundred times too large."""
        integration = await self._integration()
        transaction = await self._transaction(amount=20.0, reference="MOCK-MOLLIE-3")

        await integration.create_payment_session(transaction)
        payment_id = (await self._reload(transaction)).gateway_reference

        payment = await integration._mollie_request("GET", f"/payments/{payment_id}")
        self.assertIsInstance(payment["amount"]["value"], str)


    async def _sent_amount(self, currency_name, amount, reference):
        """The `amount` object create_payment_session put on the wire."""
        Currency = get_model("Currency")
        currency = await Currency.filter(name=currency_name).include_archived().first()
        transaction = await self._transaction(amount=amount, reference=reference)
        await transaction.update(currency=currency.id)
        transaction = await self._reload(transaction)
        integration = await self._integration()
        real = type(integration)._mollie_request
        sent = []

        async def spy(self, method, path, **kwargs):
            if method == "POST":
                sent.append(kwargs.get("json"))
            return await real(self, method, path, **kwargs)

        with patch.object(type(integration), "_mollie_request", spy):
            await integration.create_payment_session(transaction)
        return sent[0]["amount"]

    async def test_a_zero_decimal_currency_is_sent_without_decimals(self):
        """Mollie rejects "2000.00" JPY — the value carries exactly the currency's decimals."""
        self.assertEqual(await self._sent_amount("JPY", 2000, "MOCK-MOLLIE-JPY"),
                         {"currency": "JPY", "value": "2000"})
        self.assertEqual(await self._sent_amount("EUR", 20, "MOCK-MOLLIE-EUR"),
                         {"currency": "EUR", "value": "20.00"})

    async def test_a_webhook_is_confirmed_by_reading_the_payment_back(self):
        """The happy path: the unsigned call names the payment, the provider reads it from
        Mollie, and Mollie's answer (paid) is what is reported."""
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-MOLLIE-WH")
        await integration.create_payment_session(transaction)
        payment_id = (await self._reload(transaction)).gateway_reference

        result = await integration.process_webhook("", {"id": payment_id})

        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["transaction_reference"], payment_id)

    async def test_a_failed_payment_reports_mollies_reason(self):
        integration = await self._integration()
        result = await integration.process_webhook("", {"id": "tr_failMock1"})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_message"], "The card has insufficient funds.")

    async def test_a_refund_retry_does_not_refund_twice(self):
        """The refund carries an Idempotency-Key bound to the transaction, so a retry after
        a timeout is the SAME request to Mollie, which replays its first answer."""
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-MOLLIE-RF")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)
        real = type(integration)._mollie_request
        keys, bodies = [], []

        async def spy(self, method, path, **kwargs):
            keys.append((kwargs.get("headers") or {}).get("Idempotency-Key"))
            bodies.append(kwargs.get("json"))
            return await real(self, method, path, **kwargs)

        with patch.object(type(integration), "_mollie_request", spy):
            first = await integration.refund_transaction(transaction, 5.0)
            again = await integration.refund_transaction(transaction, 5.0)

        self.assertTrue(first["success"], first)
        self.assertTrue(keys[0])
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(first["refund_reference"], again["refund_reference"])
        # Mollie requires the amount on every refund; a full refund used to send {}.
        self.assertEqual(bodies[0]["amount"], {"currency": "EUR", "value": "5.00"})

    async def test_an_unreachable_gateway_is_a_message_not_a_crash(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-MOLLIE-DOWN")
        await integration.update(sandbox_url="http://127.0.0.1:9")
        try:
            integration = await self._integration()
            with self.assertRaises(UserError):
                await integration.create_payment_session(transaction)
        finally:
            await integration.update(sandbox_url=self.base_url)
