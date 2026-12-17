# SPDX-License-Identifier: Apache-2.0
"""The EU One-Stop Shop: a consumer in another member state is charged THEIR country's VAT,
at the rate that country sets for the product's category, and the quarter's VAT is
reported per country and rate — with a credit note for an earlier quarter sent back to
that quarter.

Against the SHIPPED rate table: a German seller, consumers in France, Ireland and Belgium.
Books are the case that proves the mechanism — 7% at home, 5.5% in France, 0% in Ireland —
because no mapping keyed by the seller's own rates can produce all three.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_eu_oss
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class EuOssTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.countries = {code: await Country.filter(code=code).first() for code in ("DEU", "FRA", "IRL", "BEL", "USA")}
        self.eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Versandhaus GmbH", currency=self.eur.id, country=self.countries["DEU"].id,
            tax_number="DE123456789", legal_form="GmbH",
        ))[0]
        Account = get_model("Account")
        self.payable = await Account.resolve_role("tax_payable", company_id=self.company.id)
        with as_company(self.company.id):
            self.home_vat = await self._tax("MwSt 19%", 19.0)
            self.home_reduced = await self._tax("MwSt 7%", 7.0)
            self.exempt = await self._tax("Steuerfrei", 0.0, category="Exempt", reason="§ 4 UStG")
        self.book = await self._product("Novel", "Goods", "Books", self.home_reduced)
        self.gadget = await self._product("Gadget", "Goods", "Standard", self.home_vat)
        self.consulting = await self._product("Consulting", "Services", "Standard", self.home_vat)
        self.streaming = await self._product("Streaming", "Services", "Standard", self.home_vat, electronic=True)
        await self._register()

    async def _tax(self, name, rate, category="Standard Rate", reason=None, method="Exclusive"):
        tax = (await get_model("Tax").create(
            name=name, rate=rate, applies_on="Sale", computation_method=method,
            vat_category=category, exemption_reason=reason,
            distribution_lines=[["create", {
                "account": self.payable.id, "refund_account": self.payable.id, "percentage": 100,
            }]],
        ))[0]
        await get_model("FkTaxCompany").create(tax=tax.id, company=self.company.id)
        return tax

    async def _product(self, name, supply, category, tax, electronic=False):
        product = (await get_model("Product").create(
            name=name, supply_type=supply, eu_vat_category=category, electronic_service=electronic,
            sale_taxes=[["link", [tax.id]]],
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _register(self):
        with elevate():
            return await get_model("TaxRule").register_oss_company(self.company.id)

    async def _consumer(self, code, vat=None, delivery=None):
        Contact = get_model("Contact")
        contact = (await Contact.create(
            name=f"Consumer {code}", country=self.countries[code].id, tax_number=vat, is_customer=True,
        ))[0]
        if delivery:
            address = (await Contact.create(
                name=f"Delivery {delivery}", parent=contact.id, entity_type="Address", is_shipping=True,
                country=self.countries[delivery].id,
            ))[0]
            return contact, address
        return contact, None

    async def _taxes_charged(self, variant, code, vat=None, delivery=None):
        contact, address = await self._consumer(code, vat, delivery)
        TaxRule = get_model("TaxRule")
        with as_company(self.company.id):
            rule = await TaxRule.get_tax_rule(contact, self.company, delivery=address)
            taxes = await TaxRule.line_taxes(variant, "Sale", rule)
        return [(tax.name, tax.rate) for tax in taxes]

    async def _invoice(self, contact, variant, price, on=None, doc_type="Customer Invoice", source=None):
        FinancialDocument = get_model("FinancialDocument")
        on = on or date.today()
        journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, currency=self.eur.id,
                journal=journal.id,
                date=on, due_date=on + timedelta(days=30), source_document=source,
            ))[0]
            await document.update(lines=[["create", {
                "description": "Item", "quantity": 1.0, "unit_price": price, "product": variant.id,
            }]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return await FinancialDocument.filter(id=document.id).first()

    async def _return(self, date_from, date_to):
        wizard = await get_model("OssReturnWizard").new({
            "date_from": date_from, "date_to": date_to, "company": self.company.id,
        })
        return await wizard._get_report_data()

    # ── routing ──────────────────────────────────────────────────────────────

    async def test_registering_routes_every_other_member_state(self):
        eu = await get_model("CountryGroup").filter(identifier="country_group_eu").prefetch_related("countries").first()
        with as_company(self.company.id):
            rules = await get_model("TaxRule").filter(company=self.company.id, charges_destination_vat=True).all()
        self.assertEqual(len(rules), len(eu.countries) - 1)
        self.assertNotIn(self.countries["DEU"].id, {rule.country_id for rule in rules})

    async def test_registering_again_creates_nothing(self):
        Tax = get_model("Tax")
        with as_company(self.company.id):
            before = len(await Tax.filter(eu_vat_rate__isnull=False).all())
        await self._register()
        with as_company(self.company.id):
            after = len(await Tax.filter(eu_vat_rate__isnull=False).all())
        self.assertEqual(before, after)
        self.assertGreater(before, 0)

    async def test_a_book_is_charged_each_countrys_own_book_rate(self):
        self.assertEqual(await self._taxes_charged(self.book, "FRA"), [("OSS FR 5.5%", 5.5)])
        self.assertEqual(await self._taxes_charged(self.book, "IRL"), [("OSS IE 0%", 0.0)])
        self.assertEqual(await self._taxes_charged(self.gadget, "FRA"), [("OSS FR 20%", 20.0)])

    async def test_a_business_is_not_charged_destination_vat(self):
        self.assertEqual(await self._taxes_charged(self.gadget, "FRA", vat="FR12345678901"), [("MwSt 19%", 19.0)])

    async def test_a_service_is_taxed_where_the_seller_is_unless_supplied_electronically(self):
        self.assertEqual(await self._taxes_charged(self.consulting, "FRA"), [("MwSt 19%", 19.0)])
        self.assertEqual(await self._taxes_charged(self.streaming, "FRA"), [("OSS FR 20%", 20.0)])

    async def test_goods_are_taxed_where_they_are_delivered(self):
        self.assertEqual(await self._taxes_charged(self.gadget, "FRA", delivery="BEL"), [("OSS BE 21%", 21.0)])

    async def test_an_exempt_supply_stays_exempt(self):
        variant = await self._product("Hearing test", "Goods", "Standard", self.exempt)
        self.assertEqual(await self._taxes_charged(variant, "FRA"), [("Steuerfrei", 0.0)])

    async def test_a_product_exception_overrides_its_category(self):
        await get_model("EuVatProductRate").create(product=self.gadget.product_id, country=self.countries["FRA"].id, tier="Reduced")
        reduced = await get_model("EuVatRate").rate_in_force(self.countries["FRA"].id, "Reduced")
        self.assertEqual(await self._taxes_charged(self.gadget, "FRA"), [(f"OSS FR {reduced.rate:g}%", reduced.rate)])

    async def test_an_exception_must_name_a_tier_the_country_has(self):
        from fullfinity.engine.base import ValidationError

        with self.assertRaises(ValidationError):
            await get_model("EuVatProductRate").create(
                product=self.gadget.product_id, country=self.countries["FRA"].id, tier="Parking",
            )

    async def test_vat_inclusive_prices_stay_inclusive(self):
        with as_company(self.company.id):
            inclusive = await self._tax("MwSt 19% inkl.", 19.0, method="Inclusive")
        variant = await self._product("Shop item", "Goods", "Standard", inclusive)
        await self._register()   # saving the setting again creates the inclusive taxes
        self.assertEqual(await self._taxes_charged(variant, "FRA"), [("OSS FR 20% incl.", 20.0)])

    async def test_deregistering_restores_home_vat(self):
        with elevate():
            archived = await get_model("TaxRule").deregister_oss_company(self.company.id)
        self.assertGreater(archived, 0)
        self.assertEqual(await self._taxes_charged(self.gadget, "FRA"), [("MwSt 19%", 19.0)])
        await self._register()
        self.assertEqual(await self._taxes_charged(self.gadget, "FRA"), [("OSS FR 20%", 20.0)])

    async def test_a_company_outside_the_eu_cannot_register(self):
        from fullfinity.engine.base import UserError

        company = (await get_model("Company").create(
            name="Acme Inc", currency=self.eur.id, country=self.countries["USA"].id,
        ))[0]
        with self.assertRaises(UserError), elevate():
            await get_model("TaxRule").register_oss_company(company.id)

    # ── posting ──────────────────────────────────────────────────────────────

    async def test_a_rate_that_changed_before_the_supply_is_refused(self):
        from fullfinity.engine.base import UserError

        contact, _ = await self._consumer("FRA")
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.company.id):
            journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
            document = (await FinancialDocument.create(
                type="Customer Invoice", contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.eur.id, date=date.today(), due_date=date.today(),
            ))[0]
            await document.update(lines=[["create", {
                "description": "Gadget", "quantity": 1.0, "unit_price": 100.0, "product": self.gadget.id,
            }]])
        # France raises its standard rate from yesterday: the line still charges 20%.
        await get_model("EuVatRate").create(
            identifier="test_fr_standard_raise", country=self.countries["FRA"].id, tier="Standard",
            rate=21.0, date_from=date.today() - timedelta(days=1),
        )
        await self._register()
        document = await FinancialDocument.filter(id=document.id).first()
        with self.assertRaises(UserError) as caught, as_company(self.company.id):
            await document.post()
        self.assertIn("21", str(caught.exception))

    # ── the return ───────────────────────────────────────────────────────────

    async def test_the_return_reports_per_country_rate_and_supply(self):
        french, _ = await self._consumer("FRA")
        irish, _ = await self._consumer("IRL")
        await self._invoice(french, self.book, 100.0)
        await self._invoice(french, self.gadget, 200.0)
        await self._invoice(french, self.streaming, 50.0)
        await self._invoice(irish, self.book, 80.0)
        data = await self._return(date.today() - timedelta(days=1), date.today() + timedelta(days=1))
        lines = {
            (country["country_code"], line["supply"], line["rate"]): (line["base"], line["vat"])
            for country in data["countries"] for line in country["lines"]
        }
        self.assertEqual(lines, {
            ("FR", "Goods", 20.0): (200.0, 40.0),
            ("FR", "Goods", 5.5): (100.0, 5.5),
            ("FR", "Services", 20.0): (50.0, 10.0),
            ("IE", "Goods", 0.0): (80.0, 0.0),
        })
        self.assertAlmostEqual(data["total_vat"], 55.5, places=2)
        self.assertEqual(data["corrections"], [])

    async def test_the_domestic_return_leaves_oss_vat_out(self):
        french, _ = await self._consumer("FRA")
        german, _ = await self._consumer("DEU")
        await self._invoice(french, self.gadget, 200.0)
        await self._invoice(german, self.gadget, 100.0)
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        positions = await wizard._tax_positions()
        self.assertEqual([(p["tax"].name, round(p["liability"], 2)) for p in positions], [("MwSt 19%", 19.0)])

    async def test_domestic_and_business_sales_are_not_on_the_return(self):
        german, _ = await self._consumer("DEU")
        business, _ = await self._consumer("FRA", vat="FR12345678901")
        await self._invoice(german, self.gadget, 100.0)
        await self._invoice(business, self.consulting, 100.0)
        data = await self._return(date.today() - timedelta(days=1), date.today() + timedelta(days=1))
        self.assertEqual(data["countries"], [])

    async def test_a_credit_note_for_an_earlier_quarter_corrects_that_quarter(self):
        french, _ = await self._consumer("FRA")
        earlier = date.today() - timedelta(days=200)
        invoice = await self._invoice(french, self.gadget, 200.0, on=earlier)
        await self._invoice(french, self.gadget, 50.0, doc_type="Credit Note", source=invoice.number)
        data = await self._return(date.today() - timedelta(days=1), date.today() + timedelta(days=1))
        self.assertEqual(data["countries"], [])
        quarter = f"{earlier.year} Q{(earlier.month - 1) // 3 + 1}"
        self.assertEqual(
            [(c["country_code"], c["period"], c["vat"]) for c in data["corrections"]],
            [("FR", quarter, -10.0)],
        )

    async def test_a_credit_note_in_the_same_quarter_reduces_it(self):
        french, _ = await self._consumer("FRA")
        invoice = await self._invoice(french, self.gadget, 200.0)
        await self._invoice(french, self.gadget, 50.0, doc_type="Credit Note", source=invoice.number)
        data = await self._return(date.today() - timedelta(days=1), date.today() + timedelta(days=1))
        self.assertEqual(
            [(l["base"], l["vat"]) for c in data["countries"] for l in c["lines"]], [(150.0, 30.0)],
        )

    async def test_the_threshold_counts_home_vat_goods_sold_to_eu_consumers(self):
        with elevate():
            await get_model("TaxRule").deregister_oss_company(self.company.id)
        french, _ = await self._consumer("FRA")
        business, _ = await self._consumer("BEL", vat="BE0123456789")
        await self._invoice(french, self.gadget, 300.0)       # home VAT, counts
        await self._invoice(french, self.consulting, 500.0)   # a service taxed at home, does not
        await self._invoice(business, self.gadget, 900.0)     # a business, does not
        data = await self._return(date.today() - timedelta(days=1), date.today() + timedelta(days=1))
        self.assertAlmostEqual(data["year_to_date_sales"], 300.0, places=2)

    async def test_the_return_defaults_to_the_previous_quarter_of_the_company_day(self):
        """The default period is the quarter before the company's today, not the server's:
        a hundred days on the company's clock is always another quarter, and the server's
        date does not follow the moved clock."""
        from fullfinity.engine.base import company_today

        with as_company(self.company.id), self.move_clock(days=100):
            wizard = await get_model("OssReturnWizard").new({"company": self.company.id})
            today = await company_today(self.company.id)
        this_quarter = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
        previous_end = this_quarter - timedelta(days=1)
        previous_start = date(previous_end.year, 3 * ((previous_end.month - 1) // 3) + 1, 1)
        self.assertEqual((wizard.date_from, wizard.date_to), (previous_start, previous_end))
        self.assertLess(wizard.date_to, today)
        self.assertGreater(wizard.date_to, date.today())

    async def test_the_return_renders(self):
        french, _ = await self._consumer("FRA")
        await self._invoice(french, self.book, 100.0)
        wizard = await get_model("OssReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        result = await wizard.action_generate_report()
        from fullfinity.engine.reports import generate_pdf_bytes

        admin = await self.ensure_admin_user()
        await admin.update(default_company=self.company.id)
        self.act_as(admin)
        html, _f, _m = await generate_pdf_bytes(
            report_id=result["report_id"], model="OssReturnWizard",
            report_data=result["report_data"], force_html=True,
        )
        html = html.decode()
        self.assertIn("France", html)
        self.assertIn("5.5%", html)
        self.assertIn("DE123456789", html)
