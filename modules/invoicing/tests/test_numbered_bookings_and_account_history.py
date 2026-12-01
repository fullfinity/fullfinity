# SPDX-License-Identifier: Apache-2.0
"""What the books keep, in every country.

- A journal entry or payment that was posted holds a number of its sequence. Reset to draft,
  it could be deleted, and the numbering would have a gap nobody could account for — so it
  cannot be, as an invoice cannot. One never posted can.
- A company's own number and name for an account (the per-company overlay of a shared
  account) are master data: changing or removing them is logged on the account's history,
  naming the company, as a change-log entry nobody can rewrite.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_numbered_bookings_and_account_history
"""

from datetime import date

from fullfinity.engine.base import UserError, as_company, get_model
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class NumberedBookingsAreKeptTest(InvoicingGapsTestBase):
    async def _entry(self, post=True):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = (await JournalEntry.create(
            date=date.today(), journal=self.bank_journal.id, state="Draft", reference="Umbuchung",
        ))[0]
        await JournalEntryLine.create(entry=entry, account=self.bank_account, debit=40.0, credit=0.0, label="a")
        await JournalEntryLine.create(entry=entry, account=self.expense_account, debit=0.0, credit=40.0, label="b")
        if post:
            await entry.post()
        return await JournalEntry.filter(id=entry.id).first()

    async def test_a_reset_entry_that_was_posted_cannot_be_deleted(self):
        entry = await self._entry()
        number = entry.number
        self.assertTrue(number)
        await entry.action_cancel()
        entry = await get_model("JournalEntry").filter(id=entry.id).first()
        await entry.action_reset_to_draft()
        entry = await get_model("JournalEntry").filter(id=entry.id).first()
        self.assertEqual(entry.state, "Draft")
        with self.assertRaises(UserError) as caught:
            await entry.delete()
        self.assertIn(number, str(caught.exception))
        self.assertIsNotNone(await get_model("JournalEntry").filter(id=entry.id).first())

    async def test_an_entry_never_posted_can_be_deleted(self):
        entry = await self._entry(post=False)
        await entry.delete()
        self.assertIsNone(await get_model("JournalEntry").filter(id=entry.id).first())

    async def test_a_reset_payment_that_was_posted_cannot_be_deleted(self):
        invoice = await self._create_posted_invoice(amount=150.0)
        await self._pay_invoice_full(invoice)
        Payment = get_model("Payment")
        payment = await Payment.filter(company=self.company_a.id, state="Posted").order_by("id DESC").first()
        number = payment.number
        await payment.cancel()
        payment = await Payment.filter(id=payment.id).first()
        await payment.reset()
        payment = await Payment.filter(id=payment.id).first()
        self.assertEqual(payment.state, "Draft")
        with self.assertRaises(UserError) as caught:
            await payment.delete()
        self.assertIn(number, str(caught.exception))
        self.assertIsNotNone(await Payment.filter(id=payment.id).first())


class AccountNumberingHistoryTest(InvoicingGapsTestBase):
    async def _history(self, account):
        return await get_model("Message").filter(
            model="Account", document=account.id, message_type="Tracking",
        ).order_by("id ASC").all()

    async def _overlay(self):
        Fk = get_model("FkAccountCompany")
        with as_company(self.company_a.id):
            row = await Fk.filter(account__id=self.income_account.id, company__id=self.company_a.id).first()
            if row is None:
                row = (await Fk.create(account=self.income_account.id, company=self.company_a.id,
                                       code="8400", name="Erlöse 19 % USt"))[0]
        return row

    async def test_renumbering_for_one_company_is_logged_on_the_account(self):
        row = await self._overlay()
        before = len(await self._history(self.income_account))
        old_code, old_name = row.code, row.name
        with as_company(self.company_a.id):
            await row.update(code="8401", name="Erlöse Inland")
        history = await self._history(self.income_account)
        self.assertEqual(len(history), before + 1)
        changes = history[-1].tracking_changes["changes"]
        self.assertEqual(
            [(change["field"], change["old"], change["new"]) for change in changes],
            [("company", None, self.company_a.name), ("code", old_code, "8401"),
             ("name", old_name, "Erlöse Inland")],
        )
        self.assertEqual([change["label"] for change in changes], ["Company", "Account Code", "Account Name"])

        # Writing the same number again is no change.
        with as_company(self.company_a.id):
            await row.update(code="8401")
        self.assertEqual(len(await self._history(self.income_account)), before + 1)

    async def test_removing_a_companys_number_is_logged(self):
        row = await self._overlay()
        with as_company(self.company_a.id):
            await row.update(code="8402")
            before = len(await self._history(self.income_account))
            await row.delete()
        history = await self._history(self.income_account)
        self.assertEqual(len(history), before + 1)
        changes = {change["field"]: (change["old"], change["new"]) for change in history[-1].tracking_changes["changes"]}
        self.assertEqual(changes["code"], ("8402", None))

    async def test_the_entry_cannot_be_rewritten(self):
        row = await self._overlay()
        with as_company(self.company_a.id):
            await row.update(code="8403")
        entry = (await self._history(self.income_account))[-1]
        with self.assertRaises(UserError):
            await entry.update(content="nothing happened")
