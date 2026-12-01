# SPDX-License-Identifier: Apache-2.0
"""Books must reconcile — the general-ledger checks, and the whole checker over demo data.

Each check is proven able to FAIL: a small deliberate discrepancy is built and the checker
must name it. Then the full checker (every module's checks, composed through
`__inherit__ = "BooksCheck"`) runs over every company in the demo data the run installed
and must find nothing.

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_books_check
    ./fullfinity-server -c config.yaml test -k test_books_check     # every module's demo data
"""

import uuid
from datetime import date

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class BooksCheckTestBase(TestCase):
    """A company with its own accounts and journal, so a run sees only what a test built."""

    async def setUp(self):
        Account = get_model("Account")
        sfx = str(uuid.uuid4())[:6]
        self.usd = await get_model("Currency").filter(name="USD").first()
        self.company = await get_model("Company").create(name=f"Books Check Co {sfx}", currency=self.usd.id)
        self.receivable = await Account.create(name="BC Receivable", code=f"12-{sfx}", type="Receivable", reconcile=True)
        self.income = await Account.create(name="BC Income", code=f"40-{sfx}", type="Income")
        self.bank = await Account.create(name="BC Bank", code=f"10-{sfx}", type="Bank and Cash")
        sequence = await get_model("Sequence").create(
            identifier=f"books_check_{sfx}", prefix=f"BC{sfx}-", size=4, next_number=1
        )
        self.journal = await get_model("Journal").create(
            name=f"BC Misc {sfx}", type="Miscellaneous", default_account=self.bank.id,
            company=self.company.id, currency=self.usd.id, numbering_sequence=sequence.id,
        )

    async def _entry(self, *lines, post=True):
        """An entry of (account, debit, credit) lines; posted through `post()` unless asked."""
        entry = (await get_model("JournalEntry").create(
            date=date.today(), journal=self.journal.id, currency=self.usd.id, state="Draft",
        ))[0]
        created = await get_model("JournalEntryLine").create([
            {"entry": entry.id, "account": account.id, "debit": debit, "credit": credit, "label": "Books check"}
            for account, debit, credit in lines
        ])
        if post:
            await entry.post()
        return entry, created

    async def _run(self):
        return await get_model("BooksCheck").run(self.company.id)

    def _named(self, found, check):
        return [item for item in found if item["check"] == check]


class TestGeneralLedgerChecks(BooksCheckTestBase):
    async def test_balanced_books_report_nothing(self):
        await self._entry((self.receivable, 100.0, 0.0), (self.income, 0.0, 100.0))
        await self._entry((self.bank, 40.0, 0.0), (self.receivable, 0.0, 40.0))
        self.assertEqual(await self._run(), [])

    async def test_an_unbalanced_posted_entry_is_reported(self):
        # `post()` refuses an unbalanced entry, so this one is forced to Posted the way a
        # bug would get it there: by writing the state past the check.
        entry, _lines = await self._entry((self.bank, 100.0, 0.0), (self.income, 0.0, 99.0), post=False)
        await entry.update(state="Posted")

        found = await self._run()
        balance = self._named(found, "Journal entry balance")
        self.assertEqual(len(balance), 1, found)
        self.assertEqual(balance[0]["record_ids"], [entry.id])
        self.assertAlmostEqual(balance[0]["first"], 100.0, places=2)
        self.assertAlmostEqual(balance[0]["second"], 99.0, places=2)
        trial = self._named(found, "Trial balance")
        self.assertEqual(len(trial), 1, found)
        self.assertAlmostEqual(trial[0]["difference"], 1.0, places=2)

    async def test_half_a_cent_is_within_tolerance_and_a_cent_is_not(self):
        entry, _lines = await self._entry((self.bank, 10.004, 0.0), (self.income, 0.0, 10.0), post=False)
        await entry.update(state="Posted")
        self.assertEqual(self._named(await self._run(), "Journal entry balance"), [])

        entry, _lines = await self._entry((self.bank, 10.01, 0.0), (self.income, 0.0, 10.0), post=False)
        await entry.update(state="Posted")
        self.assertEqual(len(self._named(await self._run(), "Journal entry balance")), 1)

    async def test_open_items_that_disagree_with_the_account_are_reported(self):
        """A match against a line that never posted takes 60 off the open items while the
        ledger still holds the full 100 receivable."""
        _invoice, invoice_lines = await self._entry((self.receivable, 100.0, 0.0), (self.income, 0.0, 100.0))
        _draft, draft_lines = await self._entry((self.income, 60.0, 0.0), (self.receivable, 0.0, 60.0), post=False)
        receivable_debit = next(line for line in invoice_lines if line.account_id == self.receivable.id)
        receivable_credit = next(line for line in draft_lines if line.account_id == self.receivable.id)
        await get_model("Reconciliation").create(
            debit_line=receivable_debit.id, credit_line=receivable_credit.id, amount=60.0, currency=self.usd.id,
        )

        found = self._named(await self._run(), "Open items agree with the ledger")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["record_ids"], [self.receivable.id])
        self.assertAlmostEqual(found[0]["first"], 100.0, places=2)
        self.assertAlmostEqual(found[0]["second"], 40.0, places=2)

    async def test_the_action_reports_the_outcome(self):
        await self._entry((self.receivable, 100.0, 0.0), (self.income, 0.0, 100.0))
        checker = await get_model("BooksCheck").new({})
        with as_company(self.company.id):
            result = await checker.action_check_books()
        self.assertEqual(result["color"], "green", result)

        entry, _lines = await self._entry((self.bank, 5.0, 0.0), (self.income, 0.0, 4.0), post=False)
        await entry.update(state="Posted")
        with as_company(self.company.id):
            result = await checker.action_check_books()
        self.assertEqual(result["color"], "red", result)
        self.assertIn("Journal entry balance", result["message"])


class TestDemoBooksReconcile(TestCase):
    async def test_every_company_in_the_demo_data_reconciles(self):
        """The full checker — every installed module's checks — over every company."""
        BooksCheck = get_model("BooksCheck")
        companies = await get_model("Company").filter().order_by("id ASC").all()
        self.assertTrue(companies, "no company to check")
        found = []
        for company in companies:
            found += await BooksCheck.run(company.id)
        if found:
            report = "\n".join(
                f"  [{item['company_id']}] {item['check']} — {item['subject']}: "
                f"{item['first_label']} {item['first']:.4f} vs {item['second_label']} {item['second']:.4f} "
                f"(difference {item['difference']:.4f}; {item['model']} {item['record_ids']})"
                for item in found
            )
            self.fail(f"{len(found)} discrepancies in the demo books:\n{report}")
