# SPDX-License-Identifier: Apache-2.0
"""Once time is invoiced it's frozen.

An invoiced Timesheet is a billed financial fact — the hours the customer's invoice was
drawn from. Editing or deleting it (including by zeroing its weekly-grid cell) would desync
the billed amount from the recorded time, so `timesheet_invoicing` freezes every field on an
invoiced entry via `_controlled_edits`, whose freeze also blocks its deletion. Clearing
`invoice_line` — what a credit/cancel does — lifts the freeze.

The freeze only fires with the ambient test `elevate()` OFF, so the assertions run inside
`act_as_role` (a real timesheet manager, ACL enforced) — exactly as an edit from the app would.

Run with:
    ./fullfinity-server -c config.yaml test --module timesheet_invoicing
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestTimesheetFreeze(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        # Reuse the install-default company so it matches the one act_as_role assigns its
        # role user, keeping the invoiced timesheet visible under the enforced ACL block.
        cls.company = await Company.filter().first()
        await cls.company.fetch_related("currency")
        cls.currency = cls.company.currency or await Currency.filter().first()
        cls.customer = await Contact.create(name="TS Freeze Customer", is_customer=True)

        receivable = await Account.create(
            name="AR - TSF",
            code=f"12-TSF-{str(uuid.uuid4())[:6]}",
            type="Receivable",
            reconcile=True,
        )
        seq = await Sequence.create(
            identifier=f"tsf_inv_{str(uuid.uuid4())[:8]}",
            prefix="TSF-",
            size=4,
            next_number=1,
        )
        cls.journal = await Journal.create(
            name="Sales - TSF",
            type="Sale",
            default_account=receivable.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=seq.id,
        )

    async def _invoiced_timesheet(self, hours=4.0):
        """A Timesheet linked to an invoice line → `invoiced` is True."""
        Timesheet = get_model("Timesheet")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        ts = (await Timesheet.create(
            hours=hours,
            description="Billed consulting",
            company=self.company.id,
        ))[0]
        invoice = (await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer,
            company=self.company,
            currency=self.currency,
            journal=self.journal,
            date=date.today(),
            due_date=date.today(),
        ))[0]
        line = (await FinancialDocumentLine.create(
            financial_document=invoice,
            description="Consulting hours",
            quantity=hours,
            unit_price=150.0,
        ))[0]
        await ts.update(invoice_line=line.id)
        ts = await Timesheet.filter(id=ts.id).bypass_cache().first()
        self.assertTrue(ts.invoiced, "linking an invoice line should mark the entry invoiced")
        return ts, line

    async def test_uninvoiced_time_is_editable(self):
        """The freeze must only bite billed time — ordinary entries stay editable."""
        Timesheet = get_model("Timesheet")
        ts = (await Timesheet.create(hours=2.0, description="draft", company=self.company.id))[0]
        async with self.act_as_role("timesheet_manager_group"):
            type(self).env.active_company_ids = [self.company.id]
            await ts.update(hours=3.0)
        reloaded = await Timesheet.filter(id=ts.id).bypass_cache().first()
        self.assertEqual(reloaded.hours, 3.0)

    async def test_invoiced_time_cannot_be_edited(self):
        Timesheet = get_model("Timesheet")
        ts, _line = await self._invoiced_timesheet()
        async with self.act_as_role("timesheet_manager_group"):
            type(self).env.active_company_ids = [self.company.id]
            with self.assertRaises(UserError):
                await ts.update(hours=99.0)
            # A genuinely different date — the entry's date defaults to today, so writing
            # today back would be a no-op the freeze correctly ignores (it bites on a real
            # modification, not a field's mere presence in the write).
            with self.assertRaises(UserError):
                await ts.update(date=date(2020, 1, 1))
        reloaded = await Timesheet.filter(id=ts.id).bypass_cache().first()
        self.assertEqual(reloaded.hours, 4.0, "the billed hours must be untouched")

    async def test_invoiced_time_cannot_be_deleted(self):
        """Zeroing a grid cell deletes the record — that must be blocked for billed time."""
        Timesheet = get_model("Timesheet")
        ts, _line = await self._invoiced_timesheet()
        async with self.act_as_role("timesheet_manager_group"):
            type(self).env.active_company_ids = [self.company.id]
            with self.assertRaises(UserError):
                await ts.delete()
        self.assertIsNotNone(await Timesheet.filter(id=ts.id).bypass_cache().first())

    async def test_unbilling_lifts_the_freeze(self):
        """Clearing invoice_line (what a credit/cancel does) unfreezes the entry."""
        Timesheet = get_model("Timesheet")
        ts, _line = await self._invoiced_timesheet()
        # Un-billing is an invoicing action, so the actor also administers invoices (and can
        # read the line the change-log diffs). invoice_line is the excluded transition field,
        # so clearing it is allowed even though the record still reads invoiced (old state).
        async with self.act_as_role("timesheet_manager_group", "invoicing_admin"):
            type(self).env.active_company_ids = [self.company.id]
            await ts.update(invoice_line=None)
            # Now un-invoiced, ordinary edits work again.
            await ts.update(hours=5.0)
        reloaded = await Timesheet.filter(id=ts.id).bypass_cache().first()
        self.assertFalse(reloaded.invoiced)
        self.assertEqual(reloaded.hours, 5.0)
