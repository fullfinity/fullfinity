# SPDX-License-Identifier: Apache-2.0
"""A bank or cash journal's outstanding accounts are in-transit accounts, never AR/AP.

Every company created after install had its Bank and Cash journals' Outstanding Receipts /
Outstanding Payments set to the receivable and payable (and several localizations' install
hooks did the same). Those are the payment's OTHER leg: with the outstanding-funds flow on,
money received landed in the receivable; and bank reconciliation took a payment's open
receivable for money in transit and tried to clear it into the bank — matching a customer's
unapplied payment on a statement failed outright. Found by the simulated-company run.

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_journal_outstanding_accounts
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestJournalOutstandingAccounts(TestCase):
    async def test_a_new_company_gets_in_transit_accounts(self):
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name="Outstanding Setup Co", currency=usd.id))[0]
        journals = await get_model("Journal").filter(company=company.id, type__in=["Bank", "Cash"]).prefetch_related(
            "payment_debit_account", "payment_credit_account").all()
        self.assertTrue(journals)
        for journal in journals:
            for account in (journal.payment_debit_account, journal.payment_credit_account):
                if account is not None:
                    self.assertNotIn(account.type, ("Receivable", "Payable"), journal.name)

    async def test_a_receivable_left_there_is_replaced_when_resolved(self):
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name="Outstanding Legacy Co", currency=usd.id))[0]
        journal = await get_model("Journal").filter(company=company.id, type="Bank").first()
        receivable = await get_model("Account").resolve_role("accounts_receivable", company_id=company.id)
        await journal.update(payment_debit_account=receivable.id)
        resolved = await journal.resolve_outstanding_account("Receive")
        self.assertNotEqual(resolved.id, receivable.id)
        self.assertNotIn(resolved.type, ("Receivable", "Payable"))
