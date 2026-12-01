# SPDX-License-Identifier: Apache-2.0
"""A tax split into components reports each into its own box where the return has a column
for it.

An Indian intra-state GST is one tax in the books — 18%, half central tax (CGST), half state
tax (SGST) on two distribution lines and two accounts — and two columns on GSTR-3B. So:

- every tax line knows its component, read off the distribution line for its account, on
  whatever posted it (an entry made by hand here);
- a component that names a box reports there; one that names none stays in the tax's box;
- the taxable base is reported once, through the tax's base box, not once per component —
  unless a component names a base box of its own, as a share of a purchase does (claimed and
  not claimed), when its share of the base reports there.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_tax_component_boxes
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests import test_cash_basis_tax_return as cash_basis


class TaxComponentBoxTest(cash_basis.CashBasisTaxReturnTest):
    async def setUp(self):
        await super().setUp()
        Account = get_model("Account")
        TaxReportBox = get_model("TaxReportBox")
        sfx = uuid.uuid4().hex[:6]
        loc = self.localization.id
        self.central = (await Account.create(name="CGST payable", code=f"231-{sfx}", type="Current Liability"))[0]
        self.state = (await Account.create(name="SGST payable", code=f"232-{sfx}", type="Current Liability"))[0]
        self.box_total = (await TaxReportBox.create(localization=loc, code=f"T{sfx}", name="GST", sequence=11))[0]
        self.box_central = (await TaxReportBox.create(localization=loc, code=f"C{sfx}", name="Central tax", sequence=12))[0]
        self.box_base = (await TaxReportBox.create(localization=loc, code=f"V{sfx}", name="Taxable value", sequence=13))[0]
        self.gst = (await get_model("Tax").create(
            name=f"GST 18% {sfx}", rate=18.0, computation_method="Exclusive", applies_on="Sale",
            tax_box=self.box_total.id, base_box=self.box_base.id,
        ))[0]
        Distribution = get_model("TaxDistribution")
        await Distribution.create(
            tax=self.gst.id, account=self.central.id, refund_account=self.central.id, percentage=50.0,
            tax_component="CGST", tax_box=self.box_central.id,
        )
        # SGST names no box of its own: it stays in the tax's.
        await Distribution.create(
            tax=self.gst.id, account=self.state.id, refund_account=self.state.id, percentage=50.0,
            tax_component="SGST",
        )

    async def test_each_component_reports_in_its_own_box(self):
        lines = await self._entry(date(2026, 2, 10), {
            "ar": {"account": self.ar.id, "debit": 1180.0, "credit": 0.0},
            "rev": {"account": self.rev.id, "debit": 0.0, "credit": 1000.0},
            "cgst": {"account": self.central.id, "debit": 0.0, "credit": 90.0, "tax": self.gst.id, "tax_base": 500.0},
            "sgst": {"account": self.state.id, "debit": 0.0, "credit": 90.0, "tax": self.gst.id, "tax_base": 500.0},
        })
        JournalEntryLine = get_model("JournalEntryLine")
        components = {
            key: (await JournalEntryLine.filter(id=lines[key].id).first()).tax_component or None
            for key in ("cgst", "sgst", "rev")
        }
        self.assertEqual(components, {"cgst": "CGST", "sgst": "SGST", "rev": None})

        wizard = await get_model("TaxReturnWizard").new({
            "date_from": cash_basis.Q1[0], "date_to": cash_basis.Q1[1], "company": self.company.id,
        })
        report = {b["code"]: b["value"] for b in await wizard.compute_box_report(self.localization.id)}
        self.assertEqual(
            (report[self.box_central.code], report[self.box_total.code], report[self.box_base.code]),
            (90.0, 90.0, 1000.0),
        )

    async def test_a_tax_without_component_boxes_reports_whole(self):
        lines = await self._entry(date(2026, 2, 10), {
            "ar": {"account": self.ar.id, "debit": 1180.0, "credit": 0.0},
            "rev": {"account": self.rev.id, "debit": 0.0, "credit": 1000.0},
            "cgst": {"account": self.central.id, "debit": 0.0, "credit": 90.0, "tax": self.gst.id, "tax_base": 500.0},
            "sgst": {"account": self.state.id, "debit": 0.0, "credit": 90.0, "tax": self.gst.id, "tax_base": 500.0},
        })
        await get_model("TaxDistribution").filter(tax=self.gst.id).update(tax_box=None)
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": cash_basis.Q1[0], "date_to": cash_basis.Q1[1], "company": self.company.id,
        })
        report = {b["code"]: b["value"] for b in await wizard.compute_box_report(self.localization.id)}
        self.assertEqual((report[self.box_central.code], report[self.box_total.code]), (0.0, 180.0))
        self.assertEqual(lines["cgst"].tax_id, self.gst.id)

    async def test_a_component_that_is_a_share_reports_its_base_apart(self):
        """A component naming a base box of its own (a claimed and a not-claimed share of a
        purchase) reports its share of the base there; the rest stays in the tax's."""
        box_share = (await get_model("TaxReportBox").create(
            localization=self.localization.id, code=f"S{self.box_base.code[1:]}", name="Share", sequence=14,
        ))[0]
        await get_model("TaxDistribution").filter(tax=self.gst.id, tax_component="CGST").update(base_box=box_share.id)
        await self._entry(date(2026, 2, 10), {
            "ar": {"account": self.ar.id, "debit": 1180.0, "credit": 0.0},
            "rev": {"account": self.rev.id, "debit": 0.0, "credit": 1000.0},
            "cgst": {"account": self.central.id, "debit": 0.0, "credit": 90.0, "tax": self.gst.id, "tax_base": 500.0},
            "sgst": {"account": self.state.id, "debit": 0.0, "credit": 90.0, "tax": self.gst.id, "tax_base": 500.0},
        })
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": cash_basis.Q1[0], "date_to": cash_basis.Q1[1], "company": self.company.id,
        })
        report = {b["code"]: b["value"] for b in await wizard.compute_box_report(self.localization.id)}
        self.assertEqual((report[box_share.code], report[self.box_base.code]), (500.0, 500.0))

    # The cash-basis cases are inherited; they need not run again.
    test_tax_counts_when_it_is_paid = None
    test_the_invoice_basis_counts_it_when_dated = None
    test_a_credit_note_matched_to_its_invoice_nets_out_there = None
    test_moving_to_the_cash_basis_never_counts_tax_twice = None
    test_moving_back_makes_what_is_unpaid_due_that_day = None
    test_a_sale_paid_on_the_spot_counts_on_its_date = None
