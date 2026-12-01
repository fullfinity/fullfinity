# SPDX-License-Identifier: Apache-2.0
"""Adyen driven end to end over REAL HTTP, against a spec-shaped mock gateway.

The other Adyen tests patch `_adyen_checkout_request` and assert the mapping against a dict this repo
wrote — which proves the provider agrees with itself, and cannot catch a wrong path, a
missing auth header, an amount in the wrong unit, or a field we invented. Those tests say
so themselves: the HTTP-backed methods are "out of scope" there.

These are that scope. `tests/payment_mock.py` serves Adyen's PUBLISHED response shapes and
the integration's Sandbox URL points at it, so the provider's real httpx calls, URL
construction, headers and response parsing all run. Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_adyen -k AgainstMock
"""

import importlib.util
import os
import threading
from contextlib import contextmanager
from unittest.mock import patch

import httpx

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


@contextmanager
def _on_the_wire(header=None, value=None, path_contains=""):
    """Record every request the provider sends and, for URLs containing `path_contains`,
    turn one of the mock's failure knobs on. The provider's own request code still runs."""
    original = httpx.AsyncClient.request
    sent = []

    async def request(client, method, url, **kwargs):
        if header and path_contains in str(url):
            headers = dict(kwargs.pop("headers", None) or {})
            headers[header] = value
            kwargs["headers"] = headers
        sent.append({"method": method, "url": str(url), **kwargs})
        return await original(client, method, url, **kwargs)

    with patch.object(httpx.AsyncClient, "request", request):
        yield sent


def _load_mock():
    """`tests/` is not an importable package, so load the mock by path."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    spec = importlib.util.spec_from_file_location(
        "payment_mock", os.path.join(root, "tests", "payment_mock.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AdyenAgainstMockTest(TestCase):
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
        cls.company = await Company.create(name="Adyen Mock Co", currency=cls.currency.id)

        cls.module = await Module.filter(identifier="payment_adyen").first()
        assert cls.module is not None, "payment_adyen must be installed for these tests"

        cls.integration = await Integration.create(
            name="Adyen (mock gateway)",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        # Test mode + a Sandbox URL is the whole point: every request this provider makes
        # goes to the mock instead of the live host.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            adyen_api_key="mock-api-key",
            adyen_merchant_account="MockMerchantECOM",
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
        self.assertEqual((await integration._adyen_checkout_base_url()), self.base_url)

    async def test_creating_a_session_talks_to_the_gateway(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-ADYEN-1")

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
        transaction = await self._transaction(reference="MOCK-ADYEN-2")

        await integration.create_payment_session(transaction)

        stored = (await self._reload(transaction)).gateway_reference
        self.assertTrue(stored, "the provider stored no gateway reference")

    # --- the version and the read-back ---------------------------------------------

    async def test_requests_go_to_the_pinned_checkout_version(self):
        from fullfinity.modules.payment_adyen.models.adyen_provider import ADYEN_CHECKOUT_API_VERSION

        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-ADYEN-VER")
        with _on_the_wire() as sent:
            await integration.create_payment_session(transaction)
        self.assertEqual(sent[0]["url"], f"{self.base_url}/{ADYEN_CHECKOUT_API_VERSION}/paymentLinks")
        self.assertEqual(sent[0]["json"]["amount"], {"currency": "EUR", "value": 2000})

    async def test_a_paid_link_reads_as_captured(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-ADYEN-RET")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        result = await integration.fetch_transaction_status(transaction)
        self.assertEqual(result["status"], "captured", result)
        self.assertEqual(result["amount"], 20.0)

    async def test_an_expired_link_is_not_captured(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-ADYEN-EXP")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _on_the_wire("X-Mock-Decline", "1", "/paymentLinks/"):
            result = await integration.fetch_transaction_status(transaction)
        self.assertEqual(result["status"], "cancelled", result)

    # --- refund ----------------------------------------------------------------------

    async def _paid_link(self, reference):
        """A link payment as the AUTHORISATION webhook leaves it: the link id stored,
        the PSP reference in the payment details."""
        integration = await self._integration()
        transaction = await self._transaction(reference=reference)
        await integration.create_payment_session(transaction)
        await transaction.update(payment_method_details={"payment_id": "PSPMOCK00000001"})
        return integration, await self._reload(transaction)

    async def test_a_refund_goes_to_the_psp_reference_with_an_idempotency_key(self):
        integration, transaction = await self._paid_link("MOCK-ADYEN-REF")
        with _on_the_wire() as sent:
            first = await integration.refund_transaction(transaction, amount=5.0)
            second = await integration.refund_transaction(transaction, amount=5.0)
        self.assertTrue(first["success"], first)
        self.assertTrue(sent[0]["url"].endswith("/payments/PSPMOCK00000001/refunds"), sent[0]["url"])
        self.assertEqual(sent[0]["headers"]["Idempotency-Key"], sent[1]["headers"]["Idempotency-Key"])
        # The mock, like Adyen, replays the first refund for a repeated key.
        self.assertEqual(first["refund_reference"], second["refund_reference"])

    async def test_a_link_without_a_reported_psp_reference_is_not_refunded_blind(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-ADYEN-NOPSP")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)
        with _on_the_wire() as sent:
            result = await integration.refund_transaction(transaction, amount=5.0)
        self.assertFalse(result["success"])
        self.assertEqual(sent, [], "a payment link id is not a PSP reference")

    async def test_a_refused_refund_names_adyens_reason(self):
        integration, transaction = await self._paid_link("MOCK-ADYEN-REF-ERR")
        with _on_the_wire("X-Mock-Status", "422", "/refunds"):
            result = await integration.refund_transaction(transaction, amount=5.0)
        self.assertFalse(result["success"])
        self.assertIn("The provided amount is not valid.", result["error_message"])
        self.assertNotIn("{", result["error_message"])

    # --- terminal (cloud device API) -------------------------------------------------

    async def test_a_terminal_payment_addresses_its_device_and_keeps_the_psp_reference(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-ADYEN-POS")
        with _on_the_wire() as sent:
            result = await integration.terminal_collect(transaction, "V400m-324688179", 20.0)
        self.assertEqual(result["status"], "captured", result)
        self.assertTrue(sent[0]["url"].endswith(
            "/v1/merchants/MockMerchantECOM/devices/V400m-324688179/sync"), sent[0]["url"])
        tender, psp = result["gateway_reference"].split(".")
        self.assertEqual(result["payment_method_details"]["payment_id"], psp)

    async def test_a_declined_terminal_payment_is_failed(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-ADYEN-POS-DECL")
        with _on_the_wire("X-Mock-Decline", "1", "/sync"):
            result = await integration.terminal_collect(transaction, "V400m-324688179", 20.0)
        self.assertEqual(result["status"], "failed")
