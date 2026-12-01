# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Earlier years' profit, the minority's share of this year's, and remapped accounts.

One same-currency subsidiary, 80% owned: capital 1,000 and a profit of 500 in 2024, a profit
of 300 in 2025. Consolidating 2025:

- 2024's profit is retained earnings, not a translation difference — with no currency
  movement at all, the CTA must be zero. (It used to drop the P&L before the period, so the
  CTA plug absorbed all 500.)
- The minority owns 20% of everything: 20% x (1,000 + 500 + 300) = 360. (It used to leave the
  period's profit out: 300.)
- A source account mapped onto a group account appears as the GROUP account.
"""
import uuid
from datetime import date

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class ConsolidationEarningsTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Company = get_model("Company")
        Currency = get_model("Currency")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        sfx = uuid.uuid4().hex[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.sub = await Company.create(name=f"Earnings Sub {sfx}", currency=cls.usd.id)
        cls.cash = await Account.create(name="Cash", code=f"CE10-{sfx}", type="Bank and Cash")
        cls.capital = await Account.create(name="Share Capital", code=f"CE30-{sfx}", type="Equity")
        cls.retained = await Account.create(name="Retained Earnings", code=f"CE31-{sfx}", type="Equity")
        cls.income = await Account.create(name="Local Sales", code=f"CE40-{sfx}", type="Income")
        cls.group_income = await Account.create(name="Group Revenue", code=f"GR40-{sfx}", type="Income")
        cls.nci = await Account.create(name="Minority Interest", code=f"CE35-{sfx}", type="Equity")
        cls.cta = await Account.create(name="Translation Reserve", code=f"CE36-{sfx}", type="Equity")

        # The subsidiary's Retained Earnings role points at our account.
        role = await get_model("AccountRole").filter(identifier="retained_earnings").first()
        Mapping = get_model("AccountRoleMapping")
        with as_company(cls.sub.id):
            mapping = await Mapping.filter(company=cls.sub.id, role=role.id).first()
            if mapping:
                await mapping.update(account=cls.retained.id)
            else:
                await Mapping.create(company=cls.sub.id, role=role.id, account=cls.retained.id)

        cls.journal = await Journal.create(
            name=f"Earnings Misc {sfx}", type="Miscellaneous", default_account=cls.cash.id,
            company=cls.sub.id, currency=cls.usd.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"cons_earn_{sfx}", prefix=f"CE-{sfx}-", size=4, next_number=1
            )).id,
        )
        for when, credit_account, amount in (
            (date(2024, 1, 1), cls.capital, 1000.0),
            (date(2024, 6, 30), cls.income, 500.0),
            (date(2025, 6, 30), cls.income, 300.0),
        ):
            await cls._post(when, credit_account, amount)

    @classmethod
    async def _post(cls, when, credit_account, amount):
        entry = await get_model("JournalEntry").create(journal=cls.journal.id, date=when)
        JournalEntryLine = get_model("JournalEntryLine")
        await JournalEntryLine.create(entry=entry, account=cls.cash.id, debit=amount, credit=0.0, label="In")
        await JournalEntryLine.create(entry=entry, account=credit_account.id, debit=0.0, credit=amount, label="In")
        await entry.post()

    async def _run(self, maps=()):
        group = await get_model("ConsolidationGroup").create(
            name=f"Earnings Group {uuid.uuid4().hex[:6]}", currency=self.usd.id,
            reference_company=self.sub.id, nci_account=self.nci.id, cta_account=self.cta.id,
        )
        await get_model("ConsolidationEntity").create(
            group=group.id, company=self.sub.id, ownership_percent=80.0, method="Full", sequence=10,
        )
        for source, target in maps:
            await get_model("ConsolidationAccountMap").create(
                group=group.id, source_account=source.id, target_account=target.id,
            )
        run = await get_model("ConsolidationRun").create(
            name="FY2025", group=group.id, date_from=date(2025, 1, 1), date_to=date(2025, 12, 31),
        )
        await run.action_compute()
        return await get_model("ConsolidationRun").filter(id=run.id).first()

    async def test_earlier_profit_is_retained_earnings_not_cta(self):
        run = await self._run()
        self.assertTrue(run.is_balanced)
        self.assertEqual(round(run.cta_amount, 2), 0.0)
        self.assertEqual(round(run.net_income, 2), 300.0)
        lines = await get_model("ConsolidationLine").filter(
            run__id=run.id, account=self.retained.id, line_type="Entity"
        ).all()
        self.assertEqual(round(sum(l.amount_group for l in lines), 2), -500.0)

    async def test_nci_includes_the_periods_profit(self):
        run = await self._run()
        self.assertEqual(round(run.nci_amount, 2), 360.0)  # 20% x (1,000 + 500 + 300)
        self.assertEqual(round(run.nci_net_income, 2), 60.0)  # 20% x 300

    async def test_remapped_account_reads_as_its_target(self):
        run = await self._run(maps=[(self.income, self.group_income)])
        lines = await get_model("ConsolidationLine").filter(
            run__id=run.id, account=self.group_income.id, line_type="Entity"
        ).all()
        self.assertTrue(lines)
        for line in lines:
            self.assertEqual(line.account_code, self.group_income.code)
            self.assertEqual(line.account_name, "Group Revenue")
        self.assertEqual(round(run.cta_amount, 2), 0.0)
