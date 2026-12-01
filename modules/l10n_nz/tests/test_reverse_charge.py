# SPDX-License-Identifier: Apache-2.0
"""GST on imported services under the reverse charge (GST Act 1985 s 8(4B), s 20(3C)), filled
into the GST101A from what was posted.

A business whose taxable supplies are below 95% of its total supplies adds GST to services a
non-resident supplies to it: the services and the GST are a supply it makes (Box 5, so the GST
reaches Box 8), and it claims the GST back only to the extent it uses the services for making
taxable supplies (Box 11) — the rest is not claimable and stays on the exempt-use worksheet.
Checked:

- a service used wholly for taxable supplies: Box 5 and Box 11 both take value plus GST, and
  the GST to pay is unchanged;
- a service used wholly for exempt supplies: Box 5 takes it, Box 11 does not, and the GST is
  an expense;
- mixed use: switching the setting on with a taxable use of 60% gives the company a tax that
  claims 60%, the Outside New Zealand rule applies it to a services bill from a supplier abroad,
  and Box 11 holds 60% of it;
- the setting refuses a missing percentage, switching it off maps the services back to No GST,
  and a rule the company changed is left alone.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_nz -k test_reverse_charge
"""

from datetime import date, timedelta

from fullfinity.engine.base import UserError, as_company, get_model

from fullfinity.modules.l10n_nz.tests import test_gst101a


class NewZealandReverseChargeTest(test_gst101a.NewZealandGstReturnTest):
    async def setUp(self):
        await super().setUp()
        product = (await get_model("Product").create(
            name="Cloud accounting subscription", supply_type="Services",
            purchase_taxes=[["set", [self.taxes["nz_input_gst_15"].id]]],
        ))[0]
        self.service = await get_model("ProductVariant").filter(product=product.id).first()

    async def _bill(self, amount, tax=None):
        """A bill from the supplier in Ohio for one service line — its tax named, or left to
        the product and the company's tax rule."""
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Purchase")
        line = {"description": "Subscription", "quantity": 1.0, "unit_price": amount, "product": self.service.id}
        if tax is not None:
            line["taxes"] = [["set", [tax.id]]]
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type="Vendor Bill", contact=self.abroad.id, company=self.company.id, journal=journal.id,
                currency=self.nzd.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", line]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return await FinancialDocument.filter(id=document.id).first()

    async def _ledger(self, bill):
        lines = await get_model("JournalEntryLine").filter(
            entry=bill.entry_id, tax__isnull=False,
        ).prefetch_related("account").all()
        return sorted((l.account.identifier, round(l.debit, 2), round(l.credit, 2)) for l in lines)

    async def _save(self, **values):
        with as_company(self.company.id):
            config = await get_model("Configuration").new(values)
            return await config.action_save()

    async def _services_abroad_tax(self):
        mapping = await get_model("TaxRuleTaxMapping").filter(
            tax_rule__identifier=f"nz_tax_rule_abroad_c{self.company.id}",
            tax_src=self.taxes["nz_input_gst_15"].id, applies_to="Services",
        ).prefetch_related("tax_dest").first()
        return mapping.tax_dest

    async def test_a_service_used_for_taxable_supplies_is_claimed_in_full(self):
        bill = await self._bill(1000.0, self.taxes["nz_input_reverse_charge"])
        boxes = await self._boxes()
        expected = {
            "RS": 1000.0, "RG": 150.0,
            "5": 1150.0, "7": 1150.0, "8": 150.0, "10": 150.0,       # the GST added, owed
            "PT": 1000.0, "PG": 150.0,
            "11": 1150.0, "12": 150.0, "14": 150.0,                    # and claimed back
            "XP": 0.0, "XG": 0.0,
            "15": 0.0,
        }
        self.assertEqual({code: boxes[code] for code in expected}, expected)
        # The supplier is paid the price alone; the GST is owed to Inland Revenue and claimed.
        self.assertEqual(round(bill.total_amount, 2), 1000.0)
        self.assertEqual(
            await self._ledger(bill), [("gst_payable", 0.0, 150.0), ("gst_receivable", 150.0, 0.0)],
        )

    async def test_a_service_used_for_exempt_supplies_is_not_claimed(self):
        bill = await self._bill(1000.0, self.taxes["nz_input_reverse_charge_exempt_use"])
        boxes = await self._boxes()
        expected = {"RS": 1000.0, "RG": 150.0, "5": 1150.0, "8": 150.0, "11": 0.0, "12": 0.0,
                    "XP": 1000.0, "XG": 150.0, "15": 150.0}
        self.assertEqual({code: boxes[code] for code in expected}, expected)
        self.assertEqual(
            await self._ledger(bill), [("gst_not_claimable", 150.0, 0.0), ("gst_payable", 0.0, 150.0)],
        )

    async def test_mixed_use_claims_the_taxable_share(self):
        """Switched on at 60% taxable use: the rule applies the company's own tax to a services
        bill from abroad, which owes all the GST and claims 60% of it."""
        self.assertEqual((await self._services_abroad_tax()).identifier, "nz_input_no_gst")
        result = await self._save(nz_reverse_charge_services=True, nz_imported_services_taxable_use=60.0)
        self.assertEqual(result["color"], "green")
        tax = await self._services_abroad_tax()
        self.assertEqual(tax.identifier, f"nz_input_reverse_charge_c{self.company.id}_60")

        bill = await self._bill(1000.0)
        bill_line = await get_model("FinancialDocumentLine").filter(financial_document=bill.id).prefetch_related("taxes").first()
        self.assertEqual([t.id for t in bill_line.taxes], [tax.id])
        boxes = await self._boxes()
        expected = {
            "RS": 1000.0, "RG": 150.0, "5": 1150.0, "8": 150.0,
            "PT": 600.0, "PG": 90.0, "11": 690.0, "12": 90.0,          # 60% claimed
            "XP": 400.0, "XG": 60.0,                                   # 40% not claimed
            "15": 60.0,
        }
        self.assertEqual({code: boxes[code] for code in expected}, expected)
        self.assertEqual(round(bill.total_amount, 2), 1000.0)
        self.assertEqual(
            await self._ledger(bill),
            [("gst_not_claimable", 60.0, 0.0), ("gst_payable", 0.0, 150.0), ("gst_receivable", 90.0, 0.0)],
        )

        # Another share is another tax: what was posted keeps the share it was claimed at.
        await self._save(nz_reverse_charge_services=True, nz_imported_services_taxable_use=75.0)
        self.assertEqual((await self._services_abroad_tax()).identifier, f"nz_input_reverse_charge_c{self.company.id}_75")
        self.assertEqual((await self._boxes())["11"], 690.0)

    async def test_switching_off_maps_services_back_to_no_gst(self):
        await self._save(nz_reverse_charge_services=True, nz_imported_services_taxable_use=100.0)
        self.assertEqual((await self._services_abroad_tax()).identifier, "nz_input_reverse_charge")
        result = await self._save(nz_reverse_charge_services=False, nz_imported_services_taxable_use=100.0)
        self.assertEqual(result["color"], "blue")
        self.assertEqual((await self._services_abroad_tax()).identifier, "nz_input_no_gst")

    async def test_the_taxable_use_must_be_given(self):
        with self.assertRaises(UserError):
            await self._save(nz_reverse_charge_services=True)
        self.assertEqual((await self._services_abroad_tax()).identifier, "nz_input_no_gst")

    async def test_a_rule_the_company_changed_is_left_alone(self):
        mapping = await get_model("TaxRuleTaxMapping").filter(
            tax_rule__identifier=f"nz_tax_rule_abroad_c{self.company.id}",
            tax_src=self.taxes["nz_input_gst_15"].id, applies_to="Services",
        ).first()
        await mapping.update(tax_dest=self.taxes["nz_input_exempt_use"].id)
        result = await self._save(nz_reverse_charge_services=True, nz_imported_services_taxable_use=0.0)
        self.assertEqual(result["color"], "orange")
        self.assertEqual((await self._services_abroad_tax()).identifier, "nz_input_exempt_use")

    # The GST101A cases are inherited; they need not run again.
    test_the_gst_return_from_the_books = None
    test_three_twenty_thirds_rounds_to_the_cent = None
    test_a_credit_note_reduces_the_period_it_is_issued_in = None
    test_imported_goods_owe_customs_not_the_supplier = None
