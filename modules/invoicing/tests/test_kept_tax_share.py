# SPDX-License-Identifier: Apache-2.0
"""A share of a tax the business keeps is booked but not reported.

A German flat-rate farmer (§ 24 UStG) charges 19 % on wine and owes 11.2 %: the other 7.8 % is
cancelled by a flat-rate input tax of the same size. One tax, two distribution lines — the owed
share to the VAT account, the kept share (`TaxDistribution.kept`) to an income account. So:

- every tax line knows whether it books a kept share, read off the distribution line for its
  account when it is booked;
- the return's amount box gets the owed share only; its base box the whole base;
- the net payable leaves the kept share out.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_kept_tax_share
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests import test_cash_basis_tax_return as cash_basis


class KeptTaxShareTest(cash_basis.CashBasisTaxReturnTest):
    async def setUp(self):
        await super().setUp()
        Account = get_model("Account")
        TaxReportBox = get_model("TaxReportBox")
        sfx = uuid.uuid4().hex[:6]
        loc = self.localization.id
        self.owed = (await Account.create(name="VAT payable", code=f"177-{sfx}", type="Current Liability"))[0]
        self.kept = (await Account.create(name="Flat-rate refund", code=f"895-{sfx}", type="Income"))[0]
        self.box_tax = (await TaxReportBox.create(localization=loc, code=f"K{sfx}", name="Tax owed", sequence=11))[0]
        self.box_base = (await TaxReportBox.create(localization=loc, code=f"B{sfx}", name="Base", sequence=12))[0]
        self.farm = (await get_model("Tax").create(
            name=f"Flat rate 19% {sfx}", rate=19.0, computation_method="Exclusive", applies_on="Sale",
            tax_box=self.box_tax.id, base_box=self.box_base.id,
        ))[0]
        Distribution = get_model("TaxDistribution")
        await Distribution.create(
            tax=self.farm.id, account=self.owed.id, refund_account=self.owed.id, percentage=11.2 / 19 * 100,
        )
        await Distribution.create(
            tax=self.farm.id, account=self.kept.id, refund_account=self.kept.id, percentage=7.8 / 19 * 100, kept=True,
        )

    async def _sale(self):
        return await self._entry(date(2026, 2, 10), {
            "ar": {"account": self.ar.id, "debit": 1190.0, "credit": 0.0},
            "rev": {"account": self.rev.id, "debit": 0.0, "credit": 1000.0},
            "owed": {"account": self.owed.id, "debit": 0.0, "credit": 112.0, "tax": self.farm.id, "tax_base": 589.47},
            "kept": {"account": self.kept.id, "debit": 0.0, "credit": 78.0, "tax": self.farm.id, "tax_base": 410.53},
        })

    async def test_the_kept_share_reports_its_base_but_not_its_amount(self):
        lines = await self._sale()
        JournalEntryLine = get_model("JournalEntryLine")
        flags = {key: (await JournalEntryLine.filter(id=lines[key].id).first()).tax_kept for key in ("owed", "kept", "rev")}
        self.assertEqual(flags, {"owed": False, "kept": True, "rev": False})

        wizard = await get_model("TaxReturnWizard").new({
            "date_from": cash_basis.Q1[0], "date_to": cash_basis.Q1[1], "company": self.company.id,
        })
        report = {b["code"]: b["value"] for b in await wizard.compute_box_report(self.localization.id)}
        self.assertEqual((report[self.box_tax.code], report[self.box_base.code]), (112.0, 1000.0))
        data = await wizard._get_report_data()
        # One line for the tax, not one per share, and nothing kept in what is owed. (Booked by
        # hand on a miscellaneous journal, so the return lists it as an adjustment.)
        farm_lines = [line for line in data["other_lines"] if line["tax_name"] == self.farm.name]
        self.assertEqual([(round(line["base"], 2), round(line["tax_amount"], 2)) for line in farm_lines], [(1000.0, 112.0)])
        self.assertEqual(round(data["net_tax_payable"], 2), 112.0)

    async def test_the_flag_is_read_when_booked(self):
        """Changing the tax later does not rewrite what a filed return reported."""
        lines = await self._sale()
        await get_model("TaxDistribution").filter(tax=self.farm.id, account=self.kept.id).update(kept=False)
        self.assertTrue((await get_model("JournalEntryLine").filter(id=lines["kept"].id).first()).tax_kept)

    # The cash-basis cases are inherited; they need not run again.
    test_tax_counts_when_it_is_paid = None
    test_the_invoice_basis_counts_it_when_dated = None
    test_a_credit_note_matched_to_its_invoice_nets_out_there = None
    test_moving_to_the_cash_basis_never_counts_tax_twice = None
    test_moving_back_makes_what_is_unpaid_due_that_day = None
    test_a_sale_paid_on_the_spot_counts_on_its_date = None
