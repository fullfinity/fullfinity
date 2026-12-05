# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `settle_open_full_reversals` data migration (invoicing ledger id 30).

Before posting a reversal settled it (#264), a reversed invoice and its credit note both
stayed open. The migration settles the pairs left that way — exact full reversals only — and
leaves every other open credit note for a person to apply.
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.modules.invoicing.migrations import settle_open_full_reversals
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class TestSettleOpenFullReversals(InvoicingGapsTestBase):

    async def _left_open_reversal(self, invoice, amount):
        """A credit note naming `invoice` as its source but reversing no line of it — what a
        reversal posted before #264 left: both documents open."""
        return await self._create_posted_invoice(amount=amount, tax=False, type="Credit Note",
                                                 source_document=invoice.number)

    async def _reload(self, doc):
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    async def test_an_exact_full_reversal_is_settled_once(self):
        invoice = await self._create_posted_invoice(amount=250.0, tax=False)
        note = await self._left_open_reversal(invoice, 250.0)
        self.assertEqual((await self._reload(invoice)).payment_status, "Unpaid")
        self.assertEqual((await self._reload(note)).payment_status, "Unpaid")

        await settle_open_full_reversals(env_ctx.get())
        invoice, note = await self._reload(invoice), await self._reload(note)
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertEqual(note.payment_status, "Paid")

        payments = await get_model("Payment").filter(financial_document=invoice.id).count()
        await settle_open_full_reversals(env_ctx.get())
        self.assertEqual(await get_model("Payment").filter(financial_document=invoice.id).count(), payments)

    async def test_a_partial_reversal_is_left_alone(self):
        invoice = await self._create_posted_invoice(amount=250.0, tax=False)
        note = await self._left_open_reversal(invoice, 100.0)
        await settle_open_full_reversals(env_ctx.get())
        self.assertEqual((await self._reload(invoice)).payment_status, "Unpaid")
        self.assertEqual((await self._reload(note)).payment_status, "Unpaid")

    async def test_a_part_settled_invoice_is_left_alone(self):
        invoice = await self._create_posted_invoice(amount=250.0, tax=False)
        hand = await self._create_posted_invoice(amount=50.0, tax=False, type="Credit Note")
        wizard = await get_model("ApplyCreditWizard").new({
            "target_document": invoice.id, "credit_document": hand.id,
            "amount": 50.0, "currency": self.usd.id,
        })
        await wizard.action_confirm()
        note = await self._left_open_reversal(invoice, 250.0)
        await settle_open_full_reversals(env_ctx.get())
        self.assertEqual((await self._reload(invoice)).payment_status, "Partially Paid")
        self.assertEqual((await self._reload(note)).payment_status, "Unpaid")

    async def test_two_candidate_notes_are_left_alone(self):
        invoice = await self._create_posted_invoice(amount=250.0, tax=False)
        first = await self._left_open_reversal(invoice, 250.0)
        second = await self._left_open_reversal(invoice, 250.0)
        await settle_open_full_reversals(env_ctx.get())
        self.assertEqual((await self._reload(invoice)).payment_status, "Unpaid")
        for note in (first, second):
            self.assertEqual((await self._reload(note)).payment_status, "Unpaid")
