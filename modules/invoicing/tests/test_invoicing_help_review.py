# SPDX-License-Identifier: Apache-2.0
"""Pins for product bugs found while documenting Invoicing. Each was silent:

- an invoice's, bill's or payment's journal entry could be cancelled (and reopened) by hand
  from the entry form, leaving the document Posted while its entry no longer counted;
- a draft journal entry (no number yet) had a blank title;
- the financial statements' Comparison was coded but on no form, so unreachable;
- the batch payment's Direction was a composed f-string no catalogue could translate;
- a new payment opened with a blank, required Payment Date;
- the default-tax settings said they applied "to sales"/"to purchases" when they only
  pre-fill new products.

Run: ./fullfinity-server -c config.yaml test --module invoicing -k test_invoicing_help_review
"""

from datetime import date
from pathlib import Path

import yaml

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.Q import Q
from fullfinity.engine.translation import extract_call_messages
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase
from fullfinity.modules.invoicing.tests.test_settlement_integrity import SettlementBase

_MODULE = Path(__file__).resolve().parent.parent


class DocumentOwnedEntryTest(InvoicingGapsTestBase):
    async def _entry(self, entry_id):
        return await get_model("JournalEntry").filter(id=entry_id).first()

    async def _manual_entry(self):
        JE = get_model("JournalEntry")
        entry = (await JE.create(date=date.today(), journal=self.bank_journal.id, currency=self.usd.id))[0]
        Line = get_model("JournalEntryLine")
        await Line.create(entry=entry.id, account=self.bank_account.id, debit=10.0, credit=0.0, label="x")
        await Line.create(entry=entry.id, account=self.expense_account.id, debit=0.0, credit=10.0, label="x")
        await entry.post()
        return await self._entry(entry.id)

    async def test_an_invoice_entry_cannot_be_cancelled_by_hand(self):
        invoice = await self._create_posted_invoice(amount=100.0)
        entry = await self._entry(invoice.entry_id)
        self.assertEqual(entry.owner_count, 1, "the Cancel Entry button would show on it")
        with self.assertRaises(UserError) as caught:
            await entry.action_cancel()
        self.assertIn(invoice.number, str(caught.exception))
        self.assertEqual((await self._entry(invoice.entry_id)).state, "Posted")

    async def test_a_payment_entry_cannot_be_cancelled_by_hand(self):
        invoice = await self._create_posted_invoice(amount=100.0)
        await self._pay_invoice_full(invoice)
        payment = await get_model("Payment").filter(financial_document=invoice.id).first()
        entry = await self._entry(payment.entry_id)
        self.assertEqual(entry.owner_count, 1)
        with self.assertRaises(UserError):
            await entry.action_cancel()
        self.assertEqual((await self._entry(payment.entry_id)).state, "Posted")

    async def test_a_cancelled_document_entry_cannot_be_reopened_by_hand(self):
        """Reopened and re-posted, it would book the invoice again behind a Cancelled document."""
        invoice = await self._create_posted_invoice(amount=100.0)
        await invoice.cancel()
        entry = await self._entry(invoice.entry_id)
        self.assertEqual(entry.state, "Cancelled")
        with self.assertRaises(UserError):
            await entry.action_reset_to_draft()
        self.assertEqual((await self._entry(invoice.entry_id)).state, "Cancelled")

    async def test_a_superseded_invoice_entry_stays_cancelled(self):
        """Reset and re-posted, the invoice books a NEW entry and lets go of the first. The
        first must not then become a manual entry that can be reset and posted again — that
        books the invoice twice."""
        FD = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=100.0)
        first_entry_id = invoice.entry_id
        await invoice.cancel()
        invoice = await FD.filter(id=invoice.id).first()
        await invoice.reset()
        invoice = await FD.filter(id=invoice.id).first()
        await invoice.post()
        invoice = await FD.filter(id=invoice.id).first()
        self.assertNotEqual(invoice.entry_id, first_entry_id)

        first = await self._entry(first_entry_id)
        self.assertEqual(first.owner_count, 1, "Reset to Draft would show on the superseded entry")
        with self.assertRaises(UserError) as caught:
            await first.action_reset_to_draft()
        self.assertIn(invoice.number, str(caught.exception))
        self.assertEqual((await self._entry(first_entry_id)).state, "Cancelled")

    async def test_a_superseded_payment_entry_stays_cancelled(self):
        invoice = await self._create_posted_invoice(amount=100.0)
        await self._pay_invoice_full(invoice)
        Payment = get_model("Payment")
        payment = await Payment.filter(financial_document=invoice.id).first()
        first_entry_id = payment.entry_id
        await payment.cancel()
        payment = await Payment.filter(id=payment.id).first()
        await payment.reset()
        payment = await Payment.filter(id=payment.id).first()
        await payment.post()
        payment = await Payment.filter(id=payment.id).first()
        self.assertNotEqual(payment.entry_id, first_entry_id)

        first = await self._entry(first_entry_id)
        self.assertEqual(first.owner_count, 1)
        with self.assertRaises(UserError):
            await first.action_reset_to_draft()
        self.assertEqual((await self._entry(first_entry_id)).state, "Cancelled")

    async def test_the_document_still_cancels_its_own_entry(self):
        invoice = await self._create_posted_invoice(amount=100.0)
        await invoice.cancel()
        self.assertEqual((await self._entry(invoice.entry_id)).state, "Cancelled")

    async def test_a_manual_entry_cancels_and_reopens(self):
        entry = await self._manual_entry()
        self.assertEqual(entry.owner_count, 0)
        await entry.action_cancel()
        entry = await self._entry(entry.id)
        self.assertEqual(entry.state, "Cancelled")
        await entry.action_reset_to_draft()
        self.assertEqual((await self._entry(entry.id)).state, "Draft")

    async def test_the_form_buttons_are_the_guarded_ones(self):
        """`cancel`/`reset_to_draft` are what documents call; the buttons must not be them."""
        views = yaml.safe_load((_MODULE / "views" / "journal_entry_views.yaml").read_text())
        form = next(v for v in views if v["identifier"] == "journal_entry_form_view")
        methods = {
            node["properties"]["method"]
            for node in form["arch"]
            if node.get("type") == "actionButton"
        }
        self.assertIn("action_cancel", methods)
        self.assertIn("action_reset_to_draft", methods)
        self.assertNotIn("cancel", methods)
        self.assertNotIn("reset_to_draft", methods)


class DraftEntryNameTest(InvoicingGapsTestBase):
    async def test_a_draft_entry_has_a_name(self):
        entry = (await get_model("JournalEntry").create(
            date=date.today(), journal=self.bank_journal.id, currency=self.usd.id
        ))[0]
        await entry.get_display_name()
        name = (entry.display_name or "").strip()
        self.assertTrue(name, "a draft entry rendered with a blank title")
        self.assertNotEqual(name, str(entry.id))
        self.assertIn("Draft", name)


class SmallFixesTest(InvoicingGapsTestBase):
    async def test_statement_wizards_offer_comparison(self):
        views = yaml.safe_load((_MODULE / "views" / "report_wizard_views.yaml").read_text())

        def field_names(nodes):
            for node in nodes or []:
                if node.get("type") == "field":
                    yield node.get("name")
                yield from field_names(node.get("content"))

        for identifier in (
            "profit_loss_wizard_form_view",
            "balance_sheet_wizard_form_view",
            "cash_flow_statement_wizard_form_view",
        ):
            view = next(v for v in views if v["identifier"] == identifier)
            self.assertIn("comparison", set(field_names(view["arch"])), identifier)

    async def test_profit_loss_comparison_reaches_the_report(self):
        wizard = await get_model("ProfitLossWizard").new(
            {
                "date_from": date(date.today().year, 1, 1),
                "date_to": date.today(),
                "company": self.company_a.id,
                "comparison": "Previous Year",
            }
        )
        result = await wizard.action_generate_report()
        self.assertTrue(result["report_data"].get("has_comparison"))

    async def test_batch_direction_is_a_translatable_template(self):
        messages = extract_call_messages(str(_MODULE / "models" / "batch_payment_wizard.py"))
        self.assertIn("Receive from {contact}", messages)
        self.assertIn("Pay {contact}", messages)

    async def test_a_new_payment_starts_dated_today(self):
        payment = await get_model("Payment").new({})
        self.assertEqual(payment.date, date.today())

    async def test_default_tax_hints_say_new_products(self):
        Configuration = get_model("Configuration")
        for name in ("default_sale_tax", "default_purchase_tax"):
            hint = Configuration._fields[name].hint
            self.assertIn("new product", hint, name)



class ExchangeEntryOwnedTest(SettlementBase):
    async def test_an_exchange_difference_is_refused_and_goes_with_its_settlement(self):
        """Cancelling a realized exchange difference by hand reopened the invoice short by
        exactly that amount while the match still said it was settled."""
        invoice = await self._document("Customer Invoice", 100.0, currency=self.eur, rate=1.20)
        payment = await self._payment("Receive", 100.0, self.customer, currency=self.eur)
        await payment.apply_to_document(invoice)
        match = await get_model("Reconciliation").filter(
            Q(exchange_entry__isnull=False) & Q(debit_line__entry=invoice.entry_id)
        ).first()
        JE = get_model("JournalEntry")
        fx_entry = await JE.filter(id=match.exchange_entry_id).first()
        self.assertEqual(fx_entry.owner_count, 1)
        with self.assertRaises(UserError):
            await fx_entry.action_cancel()
        self.assertEqual((await JE.filter(id=fx_entry.id).first()).state, "Posted")

        await payment.cancel()
        self.assertEqual((await JE.filter(id=fx_entry.id).first()).state, "Cancelled")
