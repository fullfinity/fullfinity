# SPDX-License-Identifier: Apache-2.0
"""An account's balance is ONE company's books, in that company's currency.

An account is shared by every company that uses it, and companies can keep their books in
different currencies. The Chart of Accounts used to add up every SELECTED company's posted
lines, so a group with a dollar company and a euro company selected saw dollars and euros
summed as plain numbers, shown with no currency at all. The balance is now the company being
acted for, and it names that company's currency.

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_account_balance_currency
"""

import uuid
from datetime import date

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class AccountBalanceCurrencyTest(TestCase):
    async def _company_books(self, name, currency, sfx, cash, income, amount):
        Company = get_model("Company")
        company = await Company.create(name=f"{name} {sfx}", currency=currency.id)
        sequence = await get_model("Sequence").create(
            identifier=f"balance_ccy_{name.lower()}_{sfx}", prefix=f"{name[:2].upper()}{sfx}-",
            size=4, next_number=1,
        )
        with as_company(company.id):
            journal = await get_model("Journal").create(
                name=f"{name} Misc {sfx}", type="Miscellaneous", default_account=cash.id,
                company=company.id, currency=currency.id, numbering_sequence=sequence.id,
            )
            entry = (await get_model("JournalEntry").create(
                date=date.today(), journal=journal.id, currency=currency.id, state="Draft",
            ))[0]
            await get_model("JournalEntryLine").create([
                {"entry": entry.id, "account": cash.id, "debit": amount, "credit": 0.0, "label": "Sale"},
                {"entry": entry.id, "account": income.id, "debit": 0.0, "credit": amount, "label": "Sale"},
            ])
            await entry.post()
        return company

    async def test_each_company_reads_its_own_balance_in_its_own_currency(self):
        sfx = uuid.uuid4().hex[:6]
        Currency = get_model("Currency")
        usd = await Currency.filter(name="USD").include_archived().first()
        eur = await Currency.filter(name="EUR").include_archived().first()
        Account = get_model("Account")
        cash = await Account.create(name=f"Shared Cash {sfx}", code=f"10-{sfx}", type="Bank and Cash")
        income = await Account.create(name=f"Shared Income {sfx}", code=f"40-{sfx}", type="Income")

        dollars = await self._company_books("Dollar Co", usd, sfx, cash, income, 100.0)
        euros = await self._company_books("Euro Co", eur, sfx, cash, income, 30.0)

        for company, currency, balance in ((dollars, usd, 100.0), (euros, eur, 30.0)):
            with as_company(company.id):
                account = await Account.filter(id=cash.id).first()
                await account.fetch_related("company_currency")
                self.assertEqual(
                    account.balance, balance,
                    "a shared account's balance must be the acting company's books only — "
                    "never another company's amounts added in a different currency",
                )
                self.assertEqual(account.company_currency.id, currency.id)
