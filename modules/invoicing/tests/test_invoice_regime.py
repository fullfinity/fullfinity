# SPDX-License-Identifier: Apache-2.0
"""What a country requires its invoices to state — the invoicing regime.

One record answers it for the printed invoice AND for posting, so both halves are pinned
here: what `report_invoice_data` hands the template (and that the rendered invoice really
carries it — a template guard that swallowed a block would leave the data green and the
paper blank), and what posting refuses.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_invoice_regime
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class InvoiceRegimeTest(InvoicingGapsTestBase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.country = (await Country.create(name="Regimeland", code="ZZR"))[0]
        self.regime = (await get_model("InvoiceRegime").create(
            country=self.country.id,
            invoice_title="Tax Invoice",
            credit_note_title="Tax Credit Note",
            tax_id_label="TRN",
            registry_label="CR No.",
        ))[0]
        await self.company_a.update(country=self.country.id, tax_number=None, company_registry=None)

    async def _draft(self, *, tax=True, product=None, currency=None, doc_type="Customer Invoice", **vals):
        FinancialDocument = get_model("FinancialDocument")
        invoice = (await FinancialDocument.create(
            type=doc_type,
            contact=(self.vendor if doc_type in ("Vendor Bill", "Debit Note") else self.customer).id,
            journal=(self.purchase_journal if doc_type in ("Vendor Bill", "Debit Note") else self.sale_journal).id,
            company=self.company_a.id,
            currency=(currency or self.usd).id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
            **vals,
        ))[0]
        line = {
            "description": "Consulting",
            "quantity": 1.0,
            "unit_price": 1000.0,
            "account": (self.expense_account if doc_type in ("Vendor Bill", "Debit Note") else self.income_account).id,
        }
        if product:
            line["product"] = product.id
        if tax:
            line["taxes"] = [["link", tax.id if tax is not True else self.tax_10.id]]
        await invoice.update(lines=[["create", line]])
        return await FinancialDocument.filter(id=invoice.id).first()

    async def _variant(self, hs_code=None):
        product = (await get_model("Product").create(
            name="Regime Widget", default_code=f"REG-{hs_code or 'NONE'}", hs_code=hs_code,
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _render_html(self, doc):
        # A print always has someone printing it; tests otherwise run with no user.
        admin = await self.ensure_admin_user()
        await admin.update(default_company=self.company_a.id)
        self.act_as(admin)
        report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
        await report.update(report_type="HTML")  # inspect HTML directly; rolled back
        content, _fn, _mt = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[doc.id]
        )
        return content.decode()

    # -- posting ------------------------------------------------------------------

    async def test_charging_tax_needs_the_sellers_tax_id(self):
        await self.regime.update(require_seller_tax_id=True)
        invoice = await self._draft()
        with self.assertRaises(UserError) as caught:
            await invoice.post()
        self.assertIn("TRN", str(caught.exception))

        await self.company_a.update(tax_number="100123456700003")
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        await invoice.post()
        self.assertEqual(invoice.state, "Posted")

    async def test_the_local_tax_number_also_states_the_seller(self):
        """Where a country has two registrations, either one on the invoice is lawful."""
        await self.regime.update(require_seller_tax_id=True)
        await self.company_a.update(local_tax_number="143/123/45678")
        invoice = await self._draft()
        await invoice.post()
        self.assertEqual(invoice.state, "Posted")

    async def test_an_invoice_charging_no_tax_needs_no_tax_id(self):
        """A business below the registration threshold charges no tax and has no number."""
        await self.regime.update(require_seller_tax_id=True)
        invoice = await self._draft(tax=False)
        await invoice.post()
        self.assertEqual(invoice.state, "Posted")

    async def test_the_company_registry_is_required_where_the_regime_says(self):
        await self.regime.update(require_company_registry=True)
        invoice = await self._draft()
        with self.assertRaises(UserError) as caught:
            await invoice.post()
        self.assertIn("CR No.", str(caught.exception))
        self.assertIn("Regimeland", str(caught.exception))

    async def test_the_legal_form_is_required_where_the_regime_asks_for_it(self):
        await self.regime.update(show_legal_form=True)
        invoice = await self._draft()
        with self.assertRaises(UserError) as caught:
            await invoice.post()
        self.assertIn("legal form", str(caught.exception))
        self.assertIn("Regimeland", str(caught.exception))

        await self.company_a.update(legal_form="SAS")
        await invoice.post()
        self.assertEqual(invoice.state, "Posted")

    async def test_a_registry_number_needs_the_registry_that_holds_it(self):
        """Refused only when a number is stated without its registry: a business with no
        registration states neither, and a sole trader's share capital and directors are
        never asked for at posting."""
        await self.regime.update(show_registry_authority=True, show_share_capital=True, show_managing_directors=True)
        invoice = await self._draft()
        await invoice.post()
        self.assertEqual(invoice.state, "Posted", "no registry number, nothing to name")

        await self.company_a.update(company_registry="123 456 789")
        second = await self._draft()
        with self.assertRaises(UserError) as caught:
            await second.post()
        self.assertIn("CR No.", str(caught.exception))

        await self.company_a.update(registry_authority="RCS Paris")
        await second.post()
        self.assertEqual(second.state, "Posted")

    async def test_a_required_hs_code_is_checked_on_every_product_line(self):
        await self.regime.update(hs_code_on_lines="Required", hs_code_label="HSN/SAC")
        invoice = await self._draft(product=await self._variant())
        with self.assertRaises(UserError) as caught:
            await invoice.post()
        self.assertIn("HSN/SAC", str(caught.exception))
        self.assertIn("Regime Widget", str(caught.exception))

        invoice = await self._draft(product=await self._variant(hs_code="847130"))
        await invoice.post()
        self.assertEqual(invoice.state, "Posted")

    async def test_a_vendor_bill_answers_to_the_vendors_country_not_ours(self):
        await self.regime.update(require_seller_tax_id=True, require_company_registry=True)
        bill = await self._draft(doc_type="Vendor Bill")
        await bill.post()
        self.assertEqual(bill.state, "Posted")

    async def test_a_country_without_a_regime_is_never_blocked(self):
        await self.regime.update(require_seller_tax_id=True)
        await self.company_a.update(country=None)
        invoice = await self._draft()
        await invoice.post()
        self.assertEqual(invoice.state, "Posted")

    # -- what the company form asks for ------------------------------------------

    async def _asked(self):
        company = await get_model("Company").filter(id=self.company_a.id).first()
        return {
            "legal_form": company.asks_legal_form,
            "share_capital": company.asks_share_capital,
            "registry_authority": company.asks_registry_authority,
            "managing_directors": company.asks_managing_directors,
            "local_tax_number": company.asks_local_tax_number,
        }

    async def test_the_company_is_asked_only_for_what_its_country_requires(self):
        """The company form shows each legal-identity field by these flags (or when it already
        holds a value), so a company is never asked for details its invoices need not state."""
        self.assertEqual(set((await self._asked()).values()), {False})

        await self.regime.update(show_legal_form=True, show_managing_directors=True, local_tax_id_label="StNr.")
        self.assertEqual(await self._asked(), {
            "legal_form": True,
            "share_capital": False,
            "registry_authority": False,
            "managing_directors": True,
            "local_tax_number": True,
        })

        await self.company_a.update(country=None)
        self.assertEqual(set((await self._asked()).values()), {False})

    async def test_the_company_form_shows_a_detail_when_asked_or_already_filled(self):
        """The rule the form applies, evaluated on the composed view: asked → shown; filled
        but not asked → still shown (it prints, so it must stay editable); neither → hidden."""
        from fullfinity.engine.q_expression_utils import evaluate_parsed_q, parse_q_expression

        await self.regime.update(show_legal_form=True)
        await self.company_a.update(managing_directors="A. Director")
        company = await get_model("Company").filter(id=self.company_a.id).first()
        record = {
            "asks_legal_form": company.asks_legal_form, "legal_form": company.legal_form,
            "asks_share_capital": company.asks_share_capital, "share_capital": company.share_capital,
            "asks_managing_directors": company.asks_managing_directors,
            "managing_directors": company.managing_directors,
        }
        view = await get_model("UiView").filter(identifier="company_form_view_invoicing").first()
        rules = {}
        for operation in view.arch["operations"]:
            value = operation["value"]
            for node in [value, *value.get("content", [])]:
                if node.get("type") == "field" and node["name"] in ("legal_form", "share_capital", "managing_directors"):
                    rules[node["name"]] = node["properties"]["visible"]
        self.assertEqual(
            {name: evaluate_parsed_q(parse_q_expression(rule), record.get) for name, rule in rules.items()},
            {"legal_form": True, "share_capital": False, "managing_directors": True},
        )

    # -- the supply period ---------------------------------------------------------

    async def test_a_supply_period_needs_a_start_and_cannot_end_before_it(self):
        invoice = await self._draft()
        with self.assertRaises(ValidationError):
            await invoice.update(supply_end_date=date.today())
        with self.assertRaises(ValidationError):
            await invoice.update(supply_date=date.today(), supply_end_date=date.today() - timedelta(days=1))
        await invoice.update(supply_date=date.today() - timedelta(days=30), supply_end_date=date.today())

    async def test_the_supply_date_is_stated_when_it_differs_or_the_regime_requires_it(self):
        invoice = await self._draft()
        self.assertIsNone((await invoice.report_invoice_data())["supply"], "same day, no regime rule: silent")

        await self.regime.update(show_supply_date=True)
        supply = (await invoice.report_invoice_data())["supply"]
        self.assertEqual(supply["start"], invoice.date, "blank reads as the invoice date — never invented")

        delivered = date.today() - timedelta(days=5)
        await invoice.update(supply_date=delivered)
        self.assertEqual((await invoice.report_invoice_data())["supply"]["start"], delivered)

        await invoice.update(supply_end_date=date.today())
        supply = (await invoice.report_invoice_data())["supply"]
        self.assertEqual((supply["start"], supply["end"]), (delivered, date.today()))
        self.assertEqual(supply["label"], "Supply Period")

    # -- what the printed invoice states -------------------------------------------

    async def test_headings_and_identifier_names_follow_the_regime(self):
        await self.company_a.update(
            tax_number="100123456700003", company_registry="1010101010",
            registry_authority="Riyadh", legal_form="LLC",
        )
        invoice = await self._draft()
        data = await invoice.report_invoice_data()
        self.assertEqual(data["title"], "Tax Invoice")
        ids = {item["label"]: item.get("value") for item in data["seller_ids"]}
        self.assertEqual(ids["TRN"], "100123456700003")
        self.assertEqual(ids["CR No."], "Riyadh 1010101010")
        self.assertEqual(ids["Legal Form"], "LLC")

        note = await self._draft(doc_type="Credit Note")
        self.assertEqual((await note.report_invoice_data())["title"], "Tax Credit Note")

        await self.company_a.update(country=None)
        plain = await invoice.report_invoice_data()
        self.assertEqual(plain["title"], "Invoice")
        self.assertIn("Tax ID", {item["label"] for item in plain["seller_ids"]})

    async def test_the_buyers_tax_id_is_named_by_the_buyers_country(self):
        await self.customer.update(country=self.country.id, tax_number="300000000000003")
        invoice = await self._draft()
        self.assertEqual((await invoice.report_invoice_data())["buyer_tax_label"], "TRN")
        await self.customer.update(country=None)
        self.assertEqual((await invoice.report_invoice_data())["buyer_tax_label"], "Tax ID")

    async def test_non_standard_tax_treatments_are_stated_once_each(self):
        Tax = get_model("Tax")
        exempt = (await Tax.create(
            name="Exempt Supply", rate=0.0, applies_on="Sale",
            vat_category="Exempt", exemption_reason="Exempt under Article 132",
        ))[0]
        reverse = (await Tax.create(
            name="Reverse Charge 0%", rate=0.0, applies_on="Sale",
            vat_category="Reverse Charge", exemption_reason="Autoliquidation",
        ))[0]
        invoice = await self._draft(tax=exempt)
        await invoice.update(lines=[["create", {
            "description": "More", "quantity": 1.0, "unit_price": 10.0,
            "account": self.income_account.id, "taxes": [["link", exempt.id]],
        }], ["create", {
            "description": "Abroad", "quantity": 1.0, "unit_price": 10.0,
            "account": self.income_account.id, "taxes": [["link", reverse.id]],
        }]])
        data = await invoice.report_invoice_data()
        self.assertEqual(
            [(m["tax"], m["reason"]) for m in data["tax_mentions"]],
            [("Exempt Supply", "Exempt under Article 132"), ("Reverse Charge 0%", "Autoliquidation")],
        )
        self.assertTrue(data["reverse_charge"])

    async def test_hs_codes_are_stated_per_line_where_the_regime_shows_them(self):
        invoice = await self._draft(product=await self._variant(hs_code="847130"))
        self.assertFalse((await invoice.report_invoice_data())["hs"]["show"])
        await self.regime.update(hs_code_on_lines="Shown", hs_code_label="HSN/SAC")
        hs = (await invoice.report_invoice_data())["hs"]
        self.assertTrue(hs["show"])
        self.assertEqual(hs["label"], "HSN/SAC")
        self.assertEqual(list(hs["codes"].values()), ["847130"])

    async def test_tax_in_company_currency_on_a_foreign_invoice(self):
        await self.regime.update(company_currency_amounts="Tax")
        domestic = await self._draft()
        self.assertIsNone((await domestic.report_invoice_data())["company_currency_tax"])

        invoice = await self._draft(currency=self.eur, exchange_rate=1.25)
        expected = round(invoice.total_tax * invoice.exchange_rate, 2)
        stated = (await invoice.report_invoice_data())["company_currency_tax"]
        self.assertEqual(stated["currency_name"], "USD")
        self.assertAlmostEqual(stated["amount"], expected, places=2)
        self.assertIsNone(await invoice.tax_in_company_currency(booked_only=True), "a draft has booked nothing")

        await invoice.post()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertAlmostEqual(await invoice.tax_in_company_currency(booked_only=True), expected, places=2)

    async def test_every_amount_in_company_currency_on_a_foreign_invoice(self):
        """Bahrain's rule: unit prices, amounts, tax and total in the company's own money.
        The lines are converted one by one and the column adds up on the page."""
        await self.regime.update(company_currency_amounts="Every Amount")
        await self.company_a.update(tax_number="100123456700003")
        invoice = await self._draft(currency=self.eur, exchange_rate=1.25)
        await invoice.post()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        stated = (await invoice.report_invoice_data())["company_currency_tax"]
        self.assertTrue(stated["all_amounts"])
        self.assertEqual(list(stated["lines"].values()), [{"unit_price": 1250.0, "subtotal": 1250.0}])
        self.assertEqual((stated["subtotal"], stated["amount"], stated["total"]), (1250.0, 125.0, 1375.0))

        html = await self._render_html(invoice)
        for anchor in ("inv_cell_price_company", "inv_company_currency_subtotal", "inv_company_currency_total",
                       "inv_company_currency_rate"):
            self.assertIn(f'data-anchor="{anchor}"', html)

    async def test_a_credit_note_cites_the_invoice_it_adjusts(self):
        await self.company_a.update(tax_number="100123456700003")
        invoice = await self._draft()
        await invoice.post()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        await invoice.action_create_reversal()
        credit_note = await get_model("FinancialDocument").filter(
            source_document=invoice.number, type="Credit Note",
        ).first()
        html = await self._render_html(credit_note)
        self.assertIn('data-anchor="inv_original_document"', html)
        self.assertIn(invoice.number, html)
        # And its date, which the UK and Singapore ask for beside the number.
        self.assertEqual((await credit_note.report_invoice_data())["original_invoice_date"], invoice.date)
        self.assertIn('data-anchor="inv_original_document_date"', html)
        self.assertNotIn('data-anchor="inv_original_document"', await self._render_html(invoice))

    async def test_the_legal_notice_is_printed(self):
        await self.regime.update(legal_notice="Late payment: three times the legal rate.")
        invoice = await self._draft()
        self.assertEqual((await invoice.report_invoice_data())["legal_notice"], "Late payment: three times the legal rate.")

    async def test_the_rendered_invoice_carries_what_the_regime_requires(self):
        """End to end: the data reaches the template and every guard passes."""
        await self.regime.update(show_supply_date=True, legal_notice="Pay on time.")
        await self.company_a.update(tax_number="100123456700003")
        await self.customer.update(tax_number="300000000000003")
        invoice = await self._draft()

        html = await self._render_html(invoice)

        self.assertIn("Tax Invoice", html)
        self.assertIn('data-anchor="inv_seller_ids"', html)
        self.assertIn("TRN: 100123456700003", html)
        self.assertIn('data-anchor="inv_supply"', html)
        self.assertIn("Pay on time.", html)
        self.assertIn('data-anchor="inv_buyer_tax_id"', html)

    async def test_a_plain_invoice_still_renders(self):
        await self.company_a.update(country=None)
        html = await self._render_html(await self._draft())
        self.assertIn("Invoice", html)
        self.assertNotIn('data-anchor="inv_supply"', html)
        self.assertNotIn('data-anchor="inv_legal_mentions"', html)

    async def test_the_totals_in_company_currency_on_a_foreign_invoice(self):
        """Singapore's rule: the total before tax, the tax and the total with it, in the
        company's own money — not each line."""
        await self.regime.update(company_currency_amounts="Totals")
        await self.company_a.update(tax_number="100123456700003")
        invoice = await self._draft(currency=self.eur, exchange_rate=1.25)
        await invoice.post()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        stated = (await invoice.report_invoice_data())["company_currency_tax"]
        self.assertEqual((stated["all_amounts"], stated["totals"]), (False, True))
        self.assertNotIn("lines", stated)
        self.assertEqual((stated["subtotal"], stated["amount"], stated["total"]), (1250.0, 125.0, 1375.0))

        html = await self._render_html(invoice)
        for anchor in ("inv_company_currency_subtotal", "inv_company_currency_tax", "inv_company_currency_total"):
            self.assertIn(f'data-anchor="{anchor}"', html)
        self.assertNotIn('data-anchor="inv_cell_price_company"', html)

    async def test_the_tax_alone_in_company_currency_states_no_totals(self):
        await self.regime.update(company_currency_amounts="Tax")
        invoice = await self._draft(currency=self.eur, exchange_rate=1.25)
        stated = (await invoice.report_invoice_data())["company_currency_tax"]
        self.assertFalse(stated["totals"])
        self.assertNotIn("total", stated)

    async def _credit_note(self, **vals):
        await self.company_a.update(tax_number="100123456700003")
        return await self._draft(doc_type="Credit Note", **vals)

    async def _post_refused(self, document):
        try:
            await document.post()
        except UserError as error:
            return str(error)
        self.fail("posting was not refused")

    async def test_a_credit_note_must_cite_its_invoice_where_the_law_says_so(self):
        await self.regime.update(credit_note_cites_invoice=True)
        self.assertIn("identify the invoice", await self._post_refused(await self._credit_note()))
        # Citing it is enough: no reason is asked for (Bahrain, the UK, Singapore).
        await (await self._credit_note(source_document="INV/2026/0001")).post()

    async def test_a_credit_note_must_say_why_where_the_law_says_so(self):
        await self.regime.update(credit_note_states_reason=True)
        self.assertIn("say why", await self._post_refused(await self._credit_note()))
        note = await self._credit_note(credit_reason="Two units returned damaged")
        await note.post()
        note = await get_model("FinancialDocument").filter(id=note.id).first()
        self.assertEqual((await note.report_invoice_data())["credit_reason"], "Two units returned damaged")
        html = await self._render_html(note)
        self.assertIn('data-anchor="inv_credit_reason"', html)
        self.assertIn("Two units returned damaged", html)

    async def test_stating_the_correction_needs_both_the_invoice_and_the_reason(self):
        await self.regime.update(credit_note_states_correction=True)
        self.assertIn("identify the invoice", await self._post_refused(
            await self._credit_note(credit_reason="Price corrected")))
        self.assertIn("say why", await self._post_refused(
            await self._credit_note(source_document="INV/2026/0001")))

    async def test_the_copy_marking_and_signatory_print_where_the_regime_asks(self):
        invoice = await self._draft()
        data = await invoice.report_invoice_data()
        self.assertEqual((data["copy_label"], data["signatory"]), (None, None))

        await self.regime.update(copy_label="Original for Recipient", show_signatory=True)
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        data = await invoice.report_invoice_data()
        self.assertEqual(data["copy_label"], "Original for Recipient")
        self.assertEqual(data["signatory"], self.company_a.display_name)
        html = await self._render_html(invoice)
        for anchor in ("inv_copy_label", "inv_signatory"):
            self.assertIn(f'data-anchor="{anchor}"', html)
        self.assertIn("Authorised Signatory", html)
