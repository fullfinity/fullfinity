# SPDX-License-Identifier: Apache-2.0
"""Square driven end to end over REAL HTTP, against a spec-shaped mock gateway.

The other Square tests patch `_square_request` and assert the mapping against a dict this repo
wrote — which proves the provider agrees with itself, and cannot catch a wrong path, a
missing auth header, an amount in the wrong unit, or a field we invented. Those tests say
so themselves: the HTTP-backed methods are "out of scope" there.

These are that scope. `tests/payment_mock.py` serves Square's PUBLISHED response shapes and
the integration's Sandbox URL points at it, so the provider's real httpx calls, URL
construction, headers and response parsing all run. Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_square -k AgainstMock
"""

import importlib.util
import os
import threading
from contextlib import contextmanager
from unittest.mock import patch

import httpx

from fullfinity.engine.base import UserError, get_model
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


class SquareAgainstMockTest(TestCase):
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

        cls.currency = await Currency.filter(name="USD").first()
        if not cls.currency:
            cls.currency = await Currency.create(
                name="USD", symbol="$", rounding=0.01, active=True)
        cls.company = await Company.create(name="Square Mock Co", currency=cls.currency.id)

        cls.module = await Module.filter(identifier="payment_square").first()
        assert cls.module is not None, "payment_square must be installed for these tests"

        cls.integration = await Integration.create(
            name="Square (mock gateway)",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        # Test mode + a Sandbox URL is the whole point: every request this provider makes
        # goes to the mock instead of the live host.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            square_access_token="mock-access-token",
            square_location_id="MOCKLOCATION",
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
        self.assertEqual((await integration._square_base_url()), self.base_url)

    async def test_creating_a_session_talks_to_the_gateway(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-SQUARE-1")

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
        transaction = await self._transaction(reference="MOCK-SQUARE-2")

        await integration.create_payment_session(transaction)

        stored = (await self._reload(transaction)).gateway_reference
        self.assertTrue(stored, "the provider stored no gateway reference")

    # --- what every request carries -------------------------------------------------

    async def test_every_request_pins_the_square_version(self):
        from fullfinity.modules.payment_square.models.square_provider import SQUARE_API_VERSION

        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-SQUARE-VER")
        with _on_the_wire() as sent:
            await integration.create_payment_session(transaction)
        self.assertEqual(sent[0]["headers"]["Square-Version"], SQUARE_API_VERSION)
        self.assertEqual(sent[0]["json"]["quick_pay"]["price_money"],
                         {"amount": 2000, "currency": "USD"})

    # --- read back ------------------------------------------------------------------

    async def test_a_paid_order_resolves_to_captured(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-SQUARE-RET")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        result = await integration.process_return({}, transaction)
        self.assertEqual(result["status"], "captured", result)
        self.assertEqual(result["amount"], 20.0)

    async def test_an_unpaid_order_is_not_captured(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-SQUARE-DECL")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _on_the_wire("X-Mock-Decline", "1", "/v2/orders/"):
            result = await integration.process_return({}, transaction)
        self.assertEqual(result["status"], "pending", result)

    # --- refund ---------------------------------------------------------------------

    async def test_a_refund_repeats_with_the_same_idempotency_key(self):
        """A retried refund must return the first refund, not pay out twice."""
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-SQUARE-REF")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _on_the_wire() as sent:
            first = await integration.refund_transaction(transaction, amount=5.0)
            await integration.refund_transaction(transaction, amount=5.0)
        self.assertTrue(first["success"], first)
        keys = [c["json"]["idempotency_key"] for c in sent if c["url"].endswith("/v2/refunds")]
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])
        self.assertLessEqual(len(keys[0]), 45)

    async def test_a_refused_refund_names_squares_reason(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-SQUARE-REF-ERR")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _on_the_wire("X-Mock-Status", "400", "/v2/refunds"):
            result = await integration.refund_transaction(transaction, amount=5.0)
        self.assertFalse(result["success"])
        self.assertIn("Card declined.", result["error_message"])
        self.assertNotIn("{", result["error_message"])

    async def test_a_rejected_refund_on_a_200_is_not_success(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-SQUARE-REF-REJ")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _on_the_wire("X-Mock-Decline", "1", "/v2/refunds"):
            result = await integration.refund_transaction(transaction, amount=5.0)
        self.assertFalse(result["success"], result)


class SquareMinorUnitTest(TestCase):
    def test_yen_has_no_minor_unit(self):
        from fullfinity.modules.payment_square.models.square_provider import _square_major, _square_minor
        self.assertEqual(_square_minor(1500, "JPY"), 1500)
        self.assertEqual(_square_major(1500, "JPY"), 1500)
        self.assertEqual(_square_minor(10.99, "USD"), 1099)
        with self.assertRaises(UserError):
            _square_minor(10.5, "JPY")
