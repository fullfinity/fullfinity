# SPDX-License-Identifier: Apache-2.0
"""Guard: the Customer Statement wizard's SEND path.

The wizard is transient, so it cannot go through the shared email render path (which needs
a persisted record to serialize) and builds its own Jinja environment instead. That
environment inherited none of the email globals, while the template body — like every
shipped template — wraps its text in `{{ t('…') }}`. Result: clicking Send raised
"'t' is undefined" and no message ever opened. This test drives the real action so the
env has to carry a translator and the body's filters.
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class TestCustomerStatementSend(PaymentTestBase):
    async def _wizard(self):
        # The statement now seeds the composer with whoever can actually be emailed —
        # the same resolution every other document uses — so the shared fixture customer
        # needs an address for that seed to exist at all.
        await self.customer.update(email="statements@customer.example")
        Wizard = get_model("CustomerStatementWizard")
        return await Wizard.new(
            {
                "contact": self.customer.id,
                "company": self.company.id,
                "statement_date": date.today(),
            }
        )

    async def test_send_renders_the_statement_email(self):
        await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        wizard = await self._wizard()

        result = await wizard.action_send_statement()

        self.assertEqual(result["type"], "send_message")
        # The English source text is the key, so an untranslated render returns it verbatim —
        # its presence proves t() resolved rather than raising.
        self.assertIn("Dear", result["rendered_body"])
        self.assertIn(self.company.name, result["rendered_subject"])
        self.assertEqual([c["email"] for c in result["contacts"]], ["statements@customer.example"])

    async def test_body_placeholders_all_resolve(self):
        """`{{ }}`/`{% %}` left in the output means a placeholder silently didn't render."""
        await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        wizard = await self._wizard()

        body = (await wizard.action_send_statement())["rendered_body"]

        self.assertNotIn("{{", body)
        self.assertNotIn("{%", body)
