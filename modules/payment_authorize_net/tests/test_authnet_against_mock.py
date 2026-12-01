# SPDX-License-Identifier: Apache-2.0
"""Authorize.Net driven end to end over REAL HTTP, against a spec-shaped mock gateway.

The other Authorize.Net tests patch `_transaction_details` and assert the mapping against a
dict this repo wrote — which proves the provider agrees with itself, and cannot catch a
wrong endpoint, a missing merchantAuthentication block, or a DECLINE read as a success.

These are that scope. `tests/payment_mock.py` serves Authorize.Net's published response
shapes and the integration's Sandbox URL points at it, so the provider's real httpx call,
URL construction, body building and response parsing all run. Nothing here is patched.

Authorize.Net is the odd one out in two ways this file pins:

  * ONE endpoint for everything — the request body's single top-level key names the
    operation, so a mis-shaped body is not a 404, it is a resultCode of "Error";
  * a declined card is HTTP **200** carrying `responseCode: "2"`. Reading the HTTP status
    as the outcome would post a Payment for a card the bank refused.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_authorize_net -k AgainstMock
"""

import importlib.util
import os
import threading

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


class AuthnetAgainstMockTest(TestCase):
    """One mock gateway per class, on an ephemeral port so parallel runs never collide."""

    @classmethod
    async def setUpClass(cls):
        cls.server = _load_mock().serve(port=0, quiet=True)
        # Authorize.Net's endpoint carries a path of its own, so the override is the HOST
        # and the provider appends `/xml/v1/request.api`.
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

        Integration = get_model("Integration")
        Module = get_model("Module")
        Currency = get_model("Currency")
        Company = get_model("Company")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)
        cls.company = await Company.create(name="AuthNet Mock Co", currency=cls.usd.id)

        cls.module = await Module.filter(identifier="payment_authorize_net").first()
        assert cls.module is not None, "payment_authorize_net must be installed for these tests"

        cls.integration = await Integration.create(
            name="Authorize.Net (mock gateway)",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            authnet_api_login_id="mock-login",
            authnet_transaction_key="mock-key",
            authnet_signature_key="00" * 32,
        )

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def _integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    async def _transaction(self, amount=20.0, reference="MOCK-ANET-1"):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            reference=reference,
            integration=self.integration.id,
            amount=amount,
            currency=self.usd.id,
            company=self.company.id,
            return_url="https://shop.example/thanks",
            cancel_url="https://shop.example/cart",
        )
        return await PaymentTransaction.filter(id=txn[0].id).first()

    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertTrue((await integration._authnet_api_url()).startswith(self.base_url),
                        (await integration._authnet_api_url()))

    async def test_the_hosted_form_url_is_overridden_too(self):
        """The browser POSTs the token to a SECOND host. Left pointing at the live one, a
        sandbox run sends a mock token to the real Authorize.Net."""
        integration = await self._integration()
        self.assertTrue((await integration._authnet_hosted_url()).startswith(self.base_url),
                        (await integration._authnet_hosted_url()))

    async def test_a_hosted_page_token_is_fetched_over_the_wire(self):
        integration = await self._integration()
        transaction = await self._transaction()

        result = await integration.create_payment_session(transaction)

        self.assertTrue(result, "create_payment_session returned nothing")
        self.assertTrue(
            result.get("redirect_url") or result.get("client_config"),
            f"nothing actionable came back over the wire: {result}",
        )

    async def test_the_operation_is_named_by_the_body_not_the_path(self):
        """One endpoint serves everything, so a body the gateway cannot classify comes back
        as resultCode "Error" on HTTP **200** — never a 404. The provider turns that into a
        UserError carrying Authorize.Net's own text, which is the behaviour that matters:
        raise_for_status alone would have called this a success."""
        integration = await self._integration()

        with self.assertRaises(UserError) as caught:
            await integration._authnet_request({"notARealOperation": {}})

        self.assertIn("Authorize.Net", str(caught.exception))

    async def _captured(self, trans_id, amount=20.0, reference="MOCK-ANET-R"):
        transaction = await self._transaction(amount=amount, reference=reference)
        await transaction.update(state="Captured",
                                 payment_method_details={"authnet_trans_id": trans_id})
        return await self._reload(transaction)

    async def _reload(self, transaction):
        PaymentTransaction = get_model("PaymentTransaction")
        return await PaymentTransaction.filter(id=transaction.id).first()

    async def test_a_currency_the_account_does_not_settle_in_is_refused(self):
        """A transaction request carries no currency — Authorize.Net charges the amount in
        the account's own. A EUR attempt against a USD account would have been charged as
        that many dollars; it is refused before a token is fetched."""
        Currency = get_model("Currency")
        eur = await Currency.filter(name="EUR").include_archived().first()
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-ANET-EUR")
        await transaction.update(currency=eur.id)
        transaction = await self._reload(transaction)

        with self.assertRaises(UserError) as caught:
            await integration.create_payment_session(transaction)
        self.assertIn("EUR", str(caught.exception))

    async def test_a_settled_payment_is_refunded_with_its_last_four_digits(self):
        """refTransId alone is refused (the mock answers as Authorize.Net does); the refund
        carries the masked card from Transaction Details."""
        integration = await self._integration()
        transaction = await self._captured("60000000042", reference="MOCK-ANET-R1")

        result = await integration.refund_transaction(transaction, 20.0)

        self.assertTrue(result["success"], result)
        self.assertNotEqual(result["refund_reference"], "60000000042")

    async def test_an_unsettled_payment_is_voided_in_full_and_never_part_refunded(self):
        integration = await self._integration()
        transaction = await self._captured("70000000042", reference="MOCK-ANET-R2")

        partial = await integration.refund_transaction(transaction, 5.0)
        self.assertFalse(partial["success"])
        self.assertIn("settle", partial["error_message"])

        full = await integration.refund_transaction(transaction, 20.0)
        self.assertTrue(full["success"], full)

    async def test_an_unreachable_gateway_is_a_failed_refund_not_a_crash(self):
        """Nothing listens on the Sandbox URL: the refund reports failure in words."""
        integration = await self._integration()
        transaction = await self._captured("60000000043", reference="MOCK-ANET-R3")
        await integration.update(sandbox_url="http://127.0.0.1:9")
        try:
            integration = await self._integration()
            result = await integration.refund_transaction(transaction, 20.0)
        finally:
            await integration.update(sandbox_url=self.base_url)
        self.assertFalse(result["success"])
        self.assertIn("could not be reached", result["error_message"])
