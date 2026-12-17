# SPDX-License-Identifier: Apache-2.0
"""The Send Payment Link wizard: round-trip survival, and a real email to send.

Two bugs are pinned here, both invisible to a hand-built wizard instance:

1. **`expires_at` came back a string.** The wizard is transient, so pressing a footer
   button posts the whole form back and rebuilds the record with `Model.new` — and JSON
   has no date type, so the Datetime arrived as an ISO string. `Send Email` then raised
   `'str' object has no attribute 'strftime'`. Only the real payload shows this; a
   `new({... datetime ...})` built in a test never does.

2. **The email had no body.** The action returned `template`/`ctx` keys the composer reads
   nothing from, naming a template that was never shipped — so the drawer opened blank,
   with no payment link in it at all.
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.utils import serialize

from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class TestSendPaymentLinkWizard(OnlinePaymentTestBase):
    async def _wizard_payload(self, amount=250.0):
        """(invoice, link, payload) — payload being exactly what the browser is handed."""
        PaymentLink = get_model("PaymentLink")
        SendPaymentLinkWizard = get_model("SendPaymentLinkWizard")

        invoice = await self.create_posted_invoice(amount=amount)
        link = await PaymentLink.create_for_document(invoice, amount=amount, expires_days=30)

        wizard = await SendPaymentLinkWizard.new(
            {},
            True,
            ctx={"default_payment_link": link.id, "default_financial_document": invoice.id},
        )
        return invoice, link, await serialize(wizard)

    async def test_expires_at_survives_the_round_trip_as_a_datetime(self):
        """Post the payload back the way /api/execute does: the Datetime must rebuild as a
        datetime, not the ISO string JSON carried it as."""
        SendPaymentLinkWizard = get_model("SendPaymentLinkWizard")
        _invoice, _link, payload = await self._wizard_payload()

        # What the browser actually sends back — the serialized form, strings and all.
        self.assertIsInstance(payload.get("expires_at"), str, "fixture no longer exercises the bug")

        wizard = await SendPaymentLinkWizard.new(payload)
        self.assertIsNotNone(wizard.expires_at)
        # The operation that used to blow up.
        self.assertTrue(wizard.expires_at.strftime("%Y-%m-%d"))

    async def test_send_email_returns_a_rendered_message_for_the_invoice(self):
        SendPaymentLinkWizard = get_model("SendPaymentLinkWizard")
        invoice, link, payload = await self._wizard_payload(amount=250.0)

        wizard = await SendPaymentLinkWizard.new(payload)
        result = await wizard.action_send_email()

        self.assertEqual(result["type"], "send_message")
        # Logged against the invoice, so the customer's copy lands in its messages.
        self.assertEqual(result["model"], "FinancialDocument")
        self.assertEqual(result["record_id"], invoice.id)

        # A real body, carrying the link the customer is meant to click.
        self.assertTrue(result.get("template_id"))
        self.assertTrue(result.get("rendered_subject"))
        self.assertIn(link.access_token, result["rendered_body"])
        self.assertIn(self.customer.email or "", str(result.get("contacts")))

    async def test_link_send_action_uses_the_same_rendered_message(self):
        """`Send Link` from the PaymentLink record itself goes through one builder, so it
        can't drift from the wizard's button."""
        PaymentLink = get_model("PaymentLink")
        invoice = await self.create_posted_invoice(amount=90.0)
        link = await PaymentLink.create_for_document(invoice, amount=90.0, expires_days=7)

        link = await PaymentLink.filter(id=link.id).first()
        result = await link.action_send_link()

        self.assertEqual(result["type"], "send_message")
        self.assertEqual(result["model"], "FinancialDocument")
        self.assertEqual(result["record_id"], invoice.id)
        self.assertIn(link.access_token, result["rendered_body"])



class TestCollectPaymentUnderRole(OnlinePaymentTestBase):
    """Collect Payment, as the billing user who raised the invoice. They could not read the
    providers, so the picker failed the moment it opened; past that, confirming could not
    create the payment attempt. Reading providers is safe because a credential comes back
    as the mask, never the key (pinned in payment_stripe's tests, where a key exists)."""

    async def test_a_billing_user_can_pick_a_provider(self):
        from fullfinity.engine.Q import Q

        Integration = get_model("Integration")
        provider = await Integration.create(
            name="Collect Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True,
        )
        async with self.act_as_role("invoicing_user"):
            offered = await Integration.name_search(
                term="", limit=20, filters=Q(provides__code="payments") & Q(enabled=True),
            )
        self.assertIn(provider.id, [p.id for p in offered])

    async def test_a_billing_user_can_collect_a_payment(self):
        Integration = get_model("Integration")
        provider = await Integration.create(
            name="Collect Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True,
        )
        # The billing user works in the company that raised the invoice, as in production.
        billing = await self.role_user("invoicing_user")
        await billing.update(
            allowed_companies=[["link", [self.company.id]]], default_company=self.company.id,
        )
        invoice = await self.create_posted_invoice(amount=120.0)
        Wizard = get_model("CollectPaymentWizard")
        async with self.act_as_role("invoicing_user"):
            wizard = await Wizard.new(
                {"integration": provider.id, "amount": 120.0}, True,
                ctx={"default_document_id": invoice.id, "default_document_model": "FinancialDocument"},
            )
            result = await wizard.action_confirm()
        self.assertEqual(result["type"], "url")
        attempt = await get_model("PaymentTransaction").filter(financial_document=invoice.id).first()
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt.amount, 120.0)
