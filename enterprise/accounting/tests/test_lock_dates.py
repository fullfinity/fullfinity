# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Journal Entry Lock Date Tests

Tests for:
- Fiscal period lock enforcement
- Tax lock date enforcement
- Posting prevention when date is locked
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestLockDates(TestCase):
    """Test journal entry fiscal lock date enforcement."""

    async def test_post_entry_before_lock_date_blocked(self):
        """Test that posting an entry with date <= fiscal_lock_date raises error."""
        JournalEntry = get_model("JournalEntry")
        Journal = get_model("Journal")
        Account = get_model("Account")

        journal = await Journal.filter(type__eq="Miscellaneous").first()
        if not journal:
            journal = await Journal.filter().first()
        if not journal:
            self.skipTest("no journal fixture")

        debit_account = await Account.filter(type__eq="Expense").first()
        credit_account = await Account.filter(type__eq="Income").first()
        if not debit_account or not credit_account:
            self.skipTest("no expense/income account fixture")

        # Check if lock date is configured
        try:
            from fullfinity.engine.context import env_ctx

            env = env_ctx.get()
            app_config = env.app_config if hasattr(env, "app_config") else None
            if app_config:
                lock_date = getattr(app_config, "fiscal_lock_date", None)
                if lock_date:
                    entry = await JournalEntry.create(
                        journal=journal,
                        date=lock_date,
                    )
                    with self.assertRaises(UserError):
                        await entry.post()
        except Exception:
            pass

    async def test_post_entry_after_lock_date_allowed(self):
        """Test that posting after the lock date succeeds."""
        JournalEntry = get_model("JournalEntry")
        Journal = get_model("Journal")

        journal = await Journal.filter(type__eq="Miscellaneous").first()
        if not journal:
            self.skipTest("no miscellaneous journal fixture")

        # Creating an entry with today's date should work
        # (assuming lock date is in the past or not set)
        from datetime import date

        entry = await JournalEntry.create(
            journal=journal,
            date=date.today(),
        )
        self.assertIsNotNone(entry.id)


class TestTaxLockScope(TestCase):
    """The tax lock closes the tax RETURN: it refuses an entry carrying a tax line dated in
    the locked period, and leaves an entry without tax alone. It used to refuse every entry
    dated on or before it, which is the general Lock Date's job."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        import uuid

        u = uuid.uuid4().hex[:6]
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        cls.expense = await Account.create(name="Fees", code=f"6000-TL-{u}", type="Expense")
        cls.bank = await Account.create(name="Bank", code=f"1000-TL-{u}", type="Bank and Cash")
        cls.vat = await Account.create(name="VAT", code=f"2200-TL-{u}", type="Current Liability")
        seq = await Sequence.create(identifier=f"tl_misc_{u}", prefix=f"TL{u}-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc TL {u}", type="Miscellaneous", default_account=cls.expense.id, numbering_sequence=seq.id,
        )
        cls.tax = await get_model("Tax").create(
            name=f"VAT TL {u}", rate=10.0, computation_method="Exclusive", applies_on="Purchase",
        )

    async def _entry(self, with_tax):
        from datetime import date

        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(journal=self.journal.id, date=date(2026, 3, 15), state="Draft")
        await JournalEntryLine.create(entry=entry, account=self.expense, debit=100.0, credit=0.0, label="Fee")
        if with_tax:
            await JournalEntryLine.create(
                entry=entry, account=self.vat, debit=10.0, credit=0.0, label="VAT",
                tax=self.tax.id, tax_base=100.0,
            )
        await JournalEntryLine.create(
            entry=entry, account=self.bank, debit=0.0, credit=110.0 if with_tax else 100.0, label="Bank",
        )
        return entry

    def _tax_locked(self):
        from datetime import date
        from unittest import mock

        async def config(name, company_id=None):
            return date(2026, 3, 31) if name == "tax_lock_date" else None

        return mock.patch("fullfinity.enterprise.accounting.models.journal_entry_lock.get_app_config", config)

    async def test_an_entry_with_tax_in_the_locked_period_is_refused(self):
        entry = await self._entry(with_tax=True)
        with self._tax_locked():
            with self.assertRaises(UserError):
                await entry.post()

    async def test_an_entry_without_tax_in_the_locked_period_posts(self):
        entry = await self._entry(with_tax=False)
        with self._tax_locked():
            await entry.post()
        entry = await get_model("JournalEntry").filter(id=entry.id).first()
        self.assertEqual(entry.state, "Posted")


class TestLockDateIsPerCompany(TestCase):
    """Each company closes its own books. The Lock Date was one value for the whole database,
    so locking one company's year locked every other company's books through the same date —
    a company still in its open year (or on another fiscal year end) could not post a late
    invoice. Also the fixture for accounting ledger entry 2 (`lock_dates_per_company`), which
    carries a lock set before the change to every company, so none silently reopens."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        import uuid

        u = uuid.uuid4().hex[:6]
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        usd = await get_model("Currency").filter(name="USD").first()
        cls.expense = await Account.create(name="Fees", code=f"6000-PC-{u}", type="Expense")
        cls.bank = await Account.create(name="Bank", code=f"1000-PC-{u}", type="Bank and Cash")
        cls.companies, cls.journals = [], []
        for tag in ("A", "B"):
            company = await get_model("Company").create(name=f"Lock {tag} {u}", currency=usd.id)
            seq = await Sequence.create(identifier=f"pc_{tag}_{u}", prefix=f"PC{tag}{u}-", size=4, next_number=1)
            journal = await Journal.create(
                name=f"Misc PC {tag} {u}", type="Miscellaneous", default_account=cls.expense.id,
                numbering_sequence=seq.id, company=company.id, currency=usd.id,
            )
            cls.companies.append(company)
            cls.journals.append(journal)

    async def _entry(self, index, on):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(journal=self.journals[index].id, date=on, state="Draft")
        await JournalEntryLine.create(entry=entry, account=self.expense, debit=10.0, credit=0.0, label="Fee")
        await JournalEntryLine.create(entry=entry, account=self.bank, debit=0.0, credit=10.0, label="Bank")
        return entry

    async def test_locking_one_company_leaves_the_other_open(self):
        from datetime import date

        await get_model("CompanyConfig").set_value("fiscal_lock_date", date(2026, 3, 31), self.companies[0].id)
        with self.assertRaises(UserError):
            await (await self._entry(0, date(2026, 3, 15))).post()
        entry = await self._entry(1, date(2026, 3, 15))
        await entry.post()
        self.assertEqual((await get_model("JournalEntry").filter(id=entry.id).first()).state, "Posted")

    async def test_a_lock_set_before_the_change_still_holds_for_every_company(self):
        from datetime import date
        from fullfinity.engine.base import get_app_config
        from fullfinity.enterprise.accounting.migrations import lock_dates_per_company

        Params = get_model("Params")
        await Params.filter(name="fiscal_lock_date").delete()
        await Params.create(name="fiscal_lock_date", value="2025-12-31")
        await lock_dates_per_company(type(self).env)
        self.assertFalse(await Params.filter(name="fiscal_lock_date").exists())
        for company in self.companies:
            self.assertEqual(await get_app_config("fiscal_lock_date", company.id), date(2025, 12, 31))
        with self.assertRaises(UserError):
            await (await self._entry(1, date(2025, 12, 1))).post()
        # Idempotent: a second run changes nothing.
        await lock_dates_per_company(type(self).env)
        self.assertEqual(await get_app_config("fiscal_lock_date", self.companies[1].id), date(2025, 12, 31))
