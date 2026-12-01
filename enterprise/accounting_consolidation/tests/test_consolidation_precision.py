# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Consolidation states each amount to its own currency's precision.

The engine rounded every local and group amount to two decimals. A Bahraini subsidiary keeps
its books in fils (three decimals), so its translated trial balance lost them — and a group
presented in dinars printed statements that no longer added up to the subsidiaries' books.

- An entity's LOCAL amounts take its company currency's precision (BHD: 3).
- GROUP amounts take the presentation currency's precision — 3 for a dinar group, 2 for a
  dollar group consolidating that same dinar subsidiary.

Run:
    ./fullfinity-server -c config.yaml test --module accounting_consolidation -k test_consolidation_precision
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ConsolidationPrecisionTest(TestCase):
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
        cls.bhd = await Currency.filter(name="BHD").include_archived().first()
        if not cls.bhd.active:
            await cls.bhd.update(active=True)
        cls.sub = await Company.create(name=f"Gulf Sub {sfx}", currency=cls.bhd.id)
        cls.cash = await Account.create(name="Cash", code=f"GP10-{sfx}", type="Bank and Cash")
        cls.capital = await Account.create(name="Share Capital", code=f"GP30-{sfx}", type="Equity")
        cls.income = await Account.create(name="Local Sales", code=f"GP40-{sfx}", type="Income")
        cls.nci = await Account.create(name="Minority Interest", code=f"GP35-{sfx}", type="Equity")
        cls.cta = await Account.create(name="Translation Reserve", code=f"GP36-{sfx}", type="Equity")

        cls.journal = await Journal.create(
            name=f"Gulf Misc {sfx}", type="Miscellaneous", default_account=cls.cash.id,
            company=cls.sub.id, currency=cls.bhd.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"cons_prec_{sfx}", prefix=f"GP-{sfx}-", size=4, next_number=1
            )).id,
        )
        for credit_account, amount in ((cls.capital, 1000.125), (cls.income, 0.375)):
            entry = await get_model("JournalEntry").create(journal=cls.journal.id, date=date(2025, 6, 30))
            JournalEntryLine = get_model("JournalEntryLine")
            await JournalEntryLine.create(entry=entry, account=cls.cash.id, debit=amount, credit=0.0, label="In")
            await JournalEntryLine.create(entry=entry, account=credit_account.id, debit=0.0, credit=amount, label="In")
            await entry.post()

    async def _run(self, currency, rate=None):
        group = await get_model("ConsolidationGroup").create(
            name=f"Gulf Group {uuid.uuid4().hex[:6]}", currency=currency.id,
            reference_company=self.sub.id, nci_account=self.nci.id, cta_account=self.cta.id,
        )
        await get_model("ConsolidationEntity").create(
            group=group.id, company=self.sub.id, ownership_percent=80.0, method="Full", sequence=10,
        )
        run = await get_model("ConsolidationRun").create(
            name="FY2025", group=group.id, date_from=date(2025, 1, 1), date_to=date(2025, 12, 31),
        )
        if rate is not None:
            # A Manual rate is kept as entered, so the test needs no currency-rate history.
            await get_model("ConsolidationRate").create(
                run=run.id, currency=self.bhd.id, closing_rate=rate, average_rate=rate,
                historical_rate=rate, source="Manual",
            )
        await run.action_compute()
        return await get_model("ConsolidationRun").filter(id=run.id).first()

    async def _entity_line(self, run, account):
        return await get_model("ConsolidationLine").filter(
            run__id=run.id, account=account.id, line_type="Entity"
        ).first()

    async def test_dinar_group_keeps_fils(self):
        run = await self._run(self.bhd)
        self.assertTrue(run.is_balanced)
        cash = await self._entity_line(run, self.cash)
        self.assertEqual(cash.amount_local, 1000.5)
        self.assertEqual(cash.amount_group, 1000.5)
        capital = await self._entity_line(run, self.capital)
        self.assertEqual(capital.amount_local, -1000.125)
        self.assertEqual(capital.amount_group, -1000.125)
        self.assertEqual(run.net_income, 0.375)
        self.assertEqual(run.nci_net_income, 0.075)  # 20% x 0.375

        from fullfinity.enterprise.accounting_consolidation.models._engine import build_consolidated_report
        bs = await build_consolidated_report(run, "Balance Sheet")
        sec = {s["label"]: s["amount"] for s in bs["sections"]}
        self.assertEqual(sec["Assets"], 1000.5)
        self.assertEqual(round(sec["Assets"] - sec["Liabilities"] - sec["Equity"], 9), 0.0)

    async def test_dollar_group_keeps_local_fils_and_states_group_in_cents(self):
        run = await self._run(self.usd, rate=2.65)
        capital = await self._entity_line(run, self.capital)
        # Local stays in fils; the group figure is in cents: 1000.125 x 2.65 = 2650.33125.
        self.assertEqual(capital.amount_local, -1000.125)
        self.assertEqual(capital.amount_group, -2650.33)
        income = await self._entity_line(run, self.income)
        self.assertEqual(income.amount_local, -0.375)
        self.assertEqual(income.amount_group, -0.99)  # 0.99375
