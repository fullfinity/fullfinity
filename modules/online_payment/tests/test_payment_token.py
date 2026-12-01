# SPDX-License-Identifier: Apache-2.0
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestPaymentToken(TestCase):
    """Saved payment method (token) model + the base off-session contract."""

    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Integration = get_model("Integration")
        Contact = get_model("Contact")

        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Tok Co {uuid.uuid4().hex[:5]}", currency=cls.usd.id)
        cls.gateway = await Integration.create(
            name=f"Gateway {uuid.uuid4().hex[:5]}",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        )
        cls.customer = await Contact.create(name="Token Customer", is_customer=True)

    async def test_display_name_from_card_details(self):
        PaymentToken = get_model("PaymentToken")
        token = await PaymentToken.create(
            token_reference=f"pm_{uuid.uuid4().hex[:10]}",
            integration=self.gateway.id,
            contact=self.customer.id,
            company=self.company.id,
            payment_method_type="card",
            payment_method_details={"brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2030},
        )
        token = await PaymentToken.filter(id=token.id).first()
        self.assertEqual(token.display_name, "Visa •••• 4242")
        self.assertEqual(token.state, "Active")

    async def test_token_reference_unique_per_gateway(self):
        PaymentToken = get_model("PaymentToken")
        ref = f"pm_{uuid.uuid4().hex[:10]}"
        await PaymentToken.create(
            token_reference=ref,
            integration=self.gateway.id,
            contact=self.customer.id,
            company=self.company.id,
        )
        with self.assertRaises(Exception):
            await PaymentToken.create(
                token_reference=ref,
                integration=self.gateway.id,
                contact=self.customer.id,
                company=self.company.id,
            )

    async def test_base_gateway_has_no_tokenization(self):
        # A non-tokenizing gateway reports unsupported and refuses off-session charges.
        self.assertFalse(await self.gateway.supports_tokenization())
        PaymentToken = get_model("PaymentToken")
        token = await PaymentToken.create(
            token_reference=f"pm_{uuid.uuid4().hex[:10]}",
            integration=self.gateway.id,
            contact=self.customer.id,
            company=self.company.id,
        )
        with self.assertRaises(Exception):
            await self.gateway.charge_saved_token(None, token, 10.0)
