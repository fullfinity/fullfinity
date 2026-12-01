# SPDX-License-Identifier: Apache-2.0
"""Cross-border VAT: self-assessed purchases, rules that tell goods from services and
"everywhere outside" from "here", and the VAT numbers a buyer-accounts treatment needs.

The self-assessed tax is the part that can go silently wrong: if its two halves do not
cancel, every reverse-charged bill shifts the company's VAT balance by its tax; if they are
booked on one side, the return shows nothing owed. So the entry and the return are both
pinned, not just the bill's total.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_cross_border_vat
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class CrossBorderVatTest(InvoicingGapsTestBase):
    async def setUp(self):
        await super().setUp()
        Tax = get_model("Tax")
        Account = get_model("Account")
        TaxReportBox = get_model("TaxReportBox")
        self.localization = await get_model("Module").filter(identifier="invoicing").first()
        loc = self.localization.id
        self.box_owed = (await TaxReportBox.create(localization=loc, code="XO", name="Owed", sequence=10))[0]
        self.box_owed_base = (await TaxReportBox.create(localization=loc, code="XB", name="Owed base", sequence=11))[0]
        self.box_input = (await TaxReportBox.create(localization=loc, code="XI", name="Input", sequence=20))[0]
        self.box_ic = (await TaxReportBox.create(localization=loc, code="XC", name="IC supplies", sequence=30))[0]
        self.box_net = (await TaxReportBox.create(
            localization=loc, code="XN", name="Net", sequence=90, formula="BXO - BXI",
        ))[0]
        self.vat_owed_account = (await Account.create(
            name="VAT owed - XB", code="2290-XB", type="Current Liability",
        ))[0]
        self.vat_input_account = (await Account.create(
            name="VAT input - XB", code="1490-XB", type="Current Assets",
        ))[0]

        self.acquisition = (await Tax.create(
            name="19% EU acquisition",
            rate=19.0,
            applies_on="Purchase",
            vat_category="Reverse Charge",
            self_assessed=True,
            self_assessed_account=self.vat_owed_account.id,
            tax_box=self.box_input.id,
            self_assessed_box=self.box_owed.id,
            self_assessed_base_box=self.box_owed_base.id,
        ))[0]
        await get_model("TaxDistribution").create(
            tax=self.acquisition.id, account=self.vat_input_account.id,
            refund_account=self.vat_input_account.id, percentage=100,
        )
        self.ic_supply = (await Tax.create(
            name="0% IC supply",
            rate=0.0,
            applies_on="Sale",
            vat_category="Intra-Community Supply",
            exemption_reason="Exempt intra-community supply",
            base_box=self.box_ic.id,
        ))[0]
        await get_model("TaxDistribution").create(
            tax=self.ic_supply.id, account=self.tax_payable_account.id,
            refund_account=self.tax_payable_account.id, percentage=100,
        )

    async def _document(self, doc_type, tax, unit_price=1000.0, contact=None, product=None):
        FinancialDocument = get_model("FinancialDocument")
        bill = doc_type in ("Vendor Bill", "Debit Note")
        document = (await FinancialDocument.create(
            type=doc_type,
            contact=(contact or (self.vendor if bill else self.customer)).id,
            journal=(self.purchase_journal if bill else self.sale_journal).id,
            company=self.company_a.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        ))[0]
        line = {
            "description": "Cross-border line",
            "quantity": 1.0,
            "unit_price": unit_price,
            "account": (self.expense_account if bill else self.income_account).id,
            "taxes": [["link", tax.id]],
        }
        if product:
            line["product"] = product.id
        await document.update(lines=[["create", line]])
        return await FinancialDocument.filter(id=document.id).first()

    async def _entry_lines(self, document):
        document = await get_model("FinancialDocument").filter(id=document.id).first()
        return await get_model("JournalEntryLine").filter(entry=document.entry_id).all()

    async def _boxes(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1),
            "date_to": date.today() + timedelta(days=1),
            "company": self.company_a.id,
        })
        return {b["code"]: b["value"] for b in await wizard.compute_box_report(self.localization.id)}

    # -- self-assessment ----------------------------------------------------------

    async def test_a_self_assessed_tax_is_not_added_to_the_bill(self):
        bill = await self._document("Vendor Bill", self.acquisition)
        self.assertAlmostEqual(bill.total_tax, 0.0, places=2)
        self.assertAlmostEqual(bill.total_amount, 1000.0, places=2)

    async def test_posting_books_the_tax_owed_and_recoverable_and_they_cancel(self):
        bill = await self._document("Vendor Bill", self.acquisition)
        await bill.post()
        lines = await self._entry_lines(bill)
        recoverable = [l for l in lines if l.account_id == self.vat_input_account.id]
        owed = [l for l in lines if l.account_id == self.vat_owed_account.id]
        self.assertEqual(len(recoverable), 1)
        self.assertEqual(len(owed), 1)
        self.assertAlmostEqual(recoverable[0].debit, 190.0, places=2)
        self.assertAlmostEqual(owed[0].credit, 190.0, places=2)
        self.assertEqual(owed[0].tax_side, "Sale")
        self.assertIsNone(recoverable[0].tax_side)
        self.assertAlmostEqual(owed[0].tax_base, 1000.0, places=2)
        # The supplier is owed the price alone.
        payable = [l for l in lines if l.account_id == self.payable_account.id]
        self.assertAlmostEqual(sum(l.credit - l.debit for l in payable), 1000.0, places=2)

    async def test_the_halves_cancel_to_the_cent(self):
        bill = await self._document("Vendor Bill", self.acquisition, unit_price=333.33)
        await bill.post()
        lines = await self._entry_lines(bill)
        recoverable = sum(l.debit - l.credit for l in lines if l.account_id == self.vat_input_account.id)
        owed = sum(l.credit - l.debit for l in lines if l.account_id == self.vat_owed_account.id)
        self.assertAlmostEqual(recoverable, 63.33, places=2)
        self.assertAlmostEqual(owed, recoverable, places=2)

    async def test_the_return_reports_the_tax_owed_and_recovered(self):
        await (await self._document("Vendor Bill", self.acquisition)).post()
        boxes = await self._boxes()
        self.assertAlmostEqual(boxes["XO"], 190.0, places=2)
        self.assertAlmostEqual(boxes["XB"], 1000.0, places=2)
        self.assertAlmostEqual(boxes["XI"], 190.0, places=2)
        self.assertAlmostEqual(boxes["XN"], 0.0, places=2)

    async def test_a_debit_note_takes_both_halves_back(self):
        await (await self._document("Vendor Bill", self.acquisition)).post()
        await (await self._document("Debit Note", self.acquisition, unit_price=400.0)).post()
        boxes = await self._boxes()
        self.assertAlmostEqual(boxes["XO"], 114.0, places=2)
        self.assertAlmostEqual(boxes["XI"], 114.0, places=2)
        self.assertAlmostEqual(boxes["XN"], 0.0, places=2)

    async def test_only_a_purchase_tax_can_be_self_assessed(self):
        with self.assertRaises(ValidationError):
            await get_model("Tax").create(name="Bad", rate=10.0, applies_on="Sale", self_assessed=True)
        with self.assertRaises(ValidationError):
            await get_model("Tax").create(
                name="Bad inclusive", rate=10.0, applies_on="Purchase", self_assessed=True,
                computation_method="Inclusive",
            )

    async def test_a_self_assessed_tax_is_not_in_the_customer_breakdown(self):
        breakdown = await get_model("Tax").compute_breakdown([([self.acquisition], 1000.0)])
        self.assertEqual(breakdown, [])

    # -- zero rates ---------------------------------------------------------------

    async def test_a_zero_rate_sale_posts_and_reports_its_base(self):
        await self.customer.update(tax_number="FR12345678901")
        await self.company_a.update(tax_number="DE123456789")
        invoice = await self._document("Customer Invoice", self.ic_supply)
        await invoice.post()
        boxes = await self._boxes()
        self.assertAlmostEqual(boxes["XC"], 1000.0, places=2)

    # -- VAT numbers --------------------------------------------------------------

    async def test_an_intra_community_supply_needs_the_customers_vat_number(self):
        await self.customer.update(tax_number=None)
        await self.company_a.update(tax_number="DE123456789")
        invoice = await self._document("Customer Invoice", self.ic_supply)
        with self.assertRaises(UserError) as caught:
            await invoice.post()
        self.assertIn("Gaps Customer", str(caught.exception))

    async def test_an_intra_community_supply_needs_the_companys_own_vat_number(self):
        await self.customer.update(tax_number="FR12345678901")
        await self.company_a.update(tax_number=None)
        invoice = await self._document("Customer Invoice", self.ic_supply)
        with self.assertRaises(UserError) as caught:
            await invoice.post()
        self.assertIn("own VAT number", str(caught.exception))

    async def test_a_contact_persons_company_supplies_the_vat_number(self):
        Contact = get_model("Contact")
        account = (await Contact.create(name="Société Acheteuse", tax_number="FR99999999999"))[0]
        person = (await Contact.create(name="Marie", parent=account.id, entity_type="Person"))[0]
        await self.company_a.update(tax_number="DE123456789")
        invoice = await self._document("Customer Invoice", self.ic_supply, contact=person)
        await invoice.post()
        self.assertEqual((await get_model("FinancialDocument").filter(id=invoice.id).first()).state, "Posted")

    async def test_a_vendor_bill_is_not_held_to_the_sellers_rules(self):
        await self.company_a.update(tax_number=None)
        await self.vendor.update(tax_number=None)
        bill = await self._document("Vendor Bill", self.acquisition)
        await bill.post()

    # -- rules --------------------------------------------------------------------

    async def _product(self, name, supply_type):
        product = (await get_model("Product").create(
            name=name, supply_type=supply_type, sale_taxes=[["link", self.tax_10.id]],
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def test_a_rule_maps_goods_and_services_differently(self):
        TaxRule = get_model("TaxRule")
        services_tax = (await get_model("Tax").create(name="0% RC services", rate=0.0, applies_on="Sale"))[0]
        rule = (await TaxRule.create(
            name="EU business", company=self.company_a.id,
            tax_mappings=[
                ["create", {"tax_src": self.tax_10.id, "tax_dest": self.ic_supply.id, "applies_to": "Goods"}],
                ["create", {"tax_src": self.tax_10.id, "tax_dest": services_tax.id, "applies_to": "Services"}],
            ],
        ))[0]
        goods = await self._product("Crate", "Goods")
        service = await self._product("Audit", "Services")
        self.assertEqual([t.id for t in await TaxRule.line_taxes(goods, "Sale", rule)], [self.ic_supply.id])
        self.assertEqual([t.id for t in await TaxRule.line_taxes(service, "Sale", rule)], [services_tax.id])

    async def test_a_restricted_mapping_overrides_the_general_one_for_its_kind(self):
        TaxRule = get_model("TaxRule")
        general = (await get_model("Tax").create(name="0% general", rate=0.0, applies_on="Sale"))[0]
        rule = (await TaxRule.create(
            name="Mixed", company=self.company_a.id,
            tax_mappings=[
                ["create", {"tax_src": self.tax_10.id, "tax_dest": self.ic_supply.id, "applies_to": "Goods"}],
                ["create", {"tax_src": self.tax_10.id, "tax_dest": general.id}],
            ],
        ))[0]
        goods = await self._product("Crate", "Goods")
        service = await self._product("Audit", "Services")
        self.assertEqual([t.id for t in await TaxRule.line_taxes(goods, "Sale", rule)], [self.ic_supply.id])
        self.assertEqual([t.id for t in await TaxRule.line_taxes(service, "Sale", rule)], [general.id])

    async def test_an_excluded_group_matches_only_a_country_known_to_be_outside_it(self):
        Country = get_model("Country")
        Contact = get_model("Contact")
        TaxRule = get_model("TaxRule")
        france = await Country.filter(code="FRA").first()
        usa = await Country.filter(code="USA").first()
        group = (await get_model("CountryGroup").create(name="Test Union", countries=[["link", [france.id]]]))[0]
        rule = (await TaxRule.create(
            name="Outside the union", company=self.company_a.id, auto_apply=True,
            excluded_country_group=group.id,
        ))[0]
        american = (await Contact.create(name="US Buyer", country=usa.id))[0]
        french = (await Contact.create(name="FR Buyer", country=france.id))[0]
        unknown = (await Contact.create(name="No Address"))[0]
        found = await TaxRule.get_tax_rule(american, self.company_a)
        self.assertEqual(found.id if found else None, rule.id)
        self.assertIsNone(await TaxRule.get_tax_rule(french, self.company_a))
        self.assertIsNone(await TaxRule.get_tax_rule(unknown, self.company_a))
