# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Factur-X (France) profile tests — CII generation, the profile render hook, BR-FR rules,
and the CII-into-PDF embedding.

Fully local: the CII XML is asserted by parsing; the PDF embedding is checked against a
fitz-generated base PDF (the invoice-report render is exercised by the route, not here).
Strict PDF/A-3 conformance is out of scope for in-process tests (needs veraPDF).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_fr_einvoice
"""

from datetime import date

import fitz
from lxml import etree

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.enterprise.einvoice.models._cii import build_cii, FACTURX_EN16931_GUIDELINE_ID, _RSM, _RAM
from fullfinity.enterprise.einvoice.models._hybrid_pdf import render_hybrid_pdf

_NS = {"rsm": _RSM, "ram": _RAM}


class TestFacturX(TestCase):
    async def _invoice(self, *, fr_complete=True):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Country = get_model("Country")
        Tax = get_model("Tax")
        Journal = get_model("Journal")
        FinancialDocument = get_model("FinancialDocument")

        fr = await Country.filter(code="FRA").first()
        eur = await Currency.filter(name="EUR").first() or (await Currency.create(name="EUR", active=True))[0]
        company = await Company.filter().first()
        await company.update(
            country=fr.id, tax_number="FR12345678901",
            company_registry="12345678900012" if fr_complete else None,  # SIRET
            iban="FR7630006000011234567890189" if fr_complete else None,
            street="1 Rue de Rivoli", city="Paris", zip="75001",
        )
        contact = (await Contact.create(
            name="Client SARL", tax_number="FR98765432109",
            street="2 Avenue des Champs", city="Lyon", zip="69001", country=fr.id,
        ))[0]
        tax = (await Tax.create(name="TVA 20%", rate=20.0, computation_method="Exclusive",
                                applies_on="Sale", vat_category="Standard Rate"))[0]
        # A real tax carries distribution lines (which account its amount posts to); without
        # them the tax-breakdown compute raises. Mirror invoicing's own taxes.
        Account = get_model("Account")
        TaxDistribution = get_model("TaxDistribution")
        _tp = await Account.resolve_role("tax_payable", company_id=company.id, required=True)
        _tr = await Account.resolve_role("tax_refund", company_id=company.id, required=True)
        await TaxDistribution.create(tax=tax.id, account=_tp.id, refund_account=_tr.id, percentage=100.0)
        journal = await Journal.filter().first()
        # The invoice is in euros: make sure a rate answers for its date, or creating it
        # depends on some other module having left one on file (it passed in the full suite
        # and failed on its own). Only when none does — a second rate on the same day is
        # refused, and the company's own currency needs none.
        CurrencyRate = get_model("CurrencyRate")
        if await CurrencyRate.get_rate(eur.id, company.id, date(2026, 4, 1)) is None:
            await CurrencyRate.create(currency=eur.id, company=company.id, date=date(2026, 1, 1), rate=1.0)
        doc = (await FinancialDocument.create(
            type="Customer Invoice", contact=contact.id, company=company.id, journal=journal.id,
            currency=eur.id, date=date(2026, 4, 1), due_date=date(2026, 4, 30),
            einvoice_profile="Factur-X (France)",
        ))[0]
        await doc.update(lines=[["create", {"description": "Prestation", "quantity": 3.0, "unit_price": 100.0,
                                       "taxes": [["set", [tax.id]]]}]])
        return await FinancialDocument.filter(id=doc.id).first()

    async def test_profile_choice_present(self):
        self.assertIn("Factur-X (France)", get_model("FinancialDocument")._fields["einvoice_profile"].choices)

    async def test_cii_structure_and_totals(self):
        doc = await self._invoice()
        root = etree.fromstring(await build_cii(doc))

        def txt(xp):
            r = root.xpath(xp, namespaces=_NS)
            return r[0].text if r else None

        self.assertTrue(root.tag.endswith("}CrossIndustryInvoice"))
        # The EN 16931 profile of Factur-X / ZUGFeRD is identified by the bare EN 16931
        # identifier — the only value the profile's Schematron accepts (FX-SCH-A-000556).
        self.assertEqual(txt("//ram:GuidelineSpecifiedDocumentContextParameter/ram:ID"), "urn:cen.eu:en16931:2017")
        self.assertEqual(FACTURX_EN16931_GUIDELINE_ID, "urn:cen.eu:en16931:2017")
        self.assertEqual(txt("//rsm:ExchangedDocument/ram:TypeCode"), "380")
        # 3 x 100 = 300 net; 20% = 60; 360 gross
        mon = "//ram:SpecifiedTradeSettlementHeaderMonetarySummation"
        self.assertEqual(txt(f"{mon}/ram:LineTotalAmount"), "300.00")
        self.assertEqual(txt(f"{mon}/ram:TaxTotalAmount"), "60.00")
        self.assertEqual(txt(f"{mon}/ram:GrandTotalAmount"), "360.00")
        self.assertEqual(txt(f"{mon}/ram:DuePayableAmount"), "360.00")
        # seller VAT + SIRET-bearing party, IBAN payment means
        self.assertEqual(txt("//ram:SellerTradeParty//ram:SpecifiedTaxRegistration/ram:ID"), "FR12345678901")
        self.assertEqual(txt("//ram:SpecifiedTradeSettlementPaymentMeans//ram:IBANID"), "FR7630006000011234567890189")

    async def test_credit_note_references_its_invoice(self):
        """BT-25: the CII names the invoice a credit note corrects."""
        doc = await self._invoice()
        await doc.update(type="Credit Note", number="AV-2026-0001", source_document="FA-2026-0007")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        root = etree.fromstring(await build_cii(doc))
        self.assertEqual(root.xpath("//rsm:ExchangedDocument/ram:TypeCode", namespaces=_NS)[0].text, "381")
        ref = root.xpath(
            "//ram:ApplicableHeaderTradeSettlement/ram:InvoiceReferencedDocument/ram:IssuerAssignedID",
            namespaces=_NS,
        )
        self.assertEqual([r.text for r in ref], ["FA-2026-0007"])

    async def test_render_hook_returns_cii(self):
        doc = await self._invoice()
        xml_text, fmt = await doc._einvoice_render()
        self.assertIn("CrossIndustryInvoice", xml_text)
        self.assertEqual(fmt, "Factur-X (France)")

    async def test_br_fr_flags_missing_siret_and_iban(self):
        doc = await self._invoice(fr_complete=False)
        errors = await doc._einvoice_profile_validation()
        self.assertTrue(any("SIRET" in e for e in errors), errors)
        self.assertTrue(any("IBAN" in e for e in errors), errors)

    async def test_hybrid_pdf_is_pdfa3_with_the_cii_inside(self):
        """The Factur-X envelope veraPDF and the Factur-X validators check: PDF/A-3 XMP with
        the fx: properties declared as an extension schema, an sRGB output intent, and the
        CII as `factur-x.xml` — an associated file (/AF, Alternative) of MIME type text/xml.
        The earlier hybrid embedded the file with none of the PDF/A-3 structure."""
        doc = await self._invoice()
        cii = await build_cii(doc)
        pdf = fitz.open(stream=await render_hybrid_pdf(doc, cii, "EN 16931"), filetype="pdf")
        try:
            self.assertEqual(pdf.embfile_names(), ["factur-x.xml"])
            self.assertEqual(pdf.embfile_get("factur-x.xml"), cii)
            xmp = pdf.get_xml_metadata()
            self.assertIn('pdfaid:part="3"', xmp)
            self.assertIn("<pdfaSchema:prefix>fx</pdfaSchema:prefix>", xmp)
            self.assertIn("<fx:ConformanceLevel>EN 16931</fx:ConformanceLevel>", xmp)
            self.assertIn("<fx:DocumentFileName>factur-x.xml</fx:DocumentFileName>", xmp)
            catalog = pdf.pdf_catalog()
            self.assertEqual(pdf.xref_get_key(catalog, "OutputIntents")[0], "array")
            kind, af = pdf.xref_get_key(catalog, "AF")
            refs = [int(r) for r in af.strip("[]").replace("0 R", "").split()]
            self.assertEqual(len(refs), 1, af)  # listed once
            self.assertEqual(pdf.xref_get_key(refs[0], "AFRelationship"), ("name", "/Alternative"))
            self.assertEqual(pdf.xref_get_key(refs[0], "UF")[1], "factur-x.xml")
            stream = int(pdf.xref_get_key(refs[0], "EF/F")[1].split()[0])
            self.assertIn(pdf.xref_get_key(stream, "Subtype")[1].lower(), ("/text#2fxml", "/text/xml"))
            # PDF/A forbids image interpolation (ISO 19005-3 6.2.8) — veraPDF refused the
            # printed invoice's QR code and its soft mask for asking for it.
            images = [x for x in range(1, pdf.xref_length()) if pdf.xref_get_key(x, "Subtype")[1] == "/Image"]
            self.assertTrue(images, "the printed invoice carries no image to check")
            self.assertEqual([x for x in images if pdf.xref_get_key(x, "Interpolate")[1] == "true"], [])
        finally:
            pdf.close()

    async def test_hybrid_flag_and_download(self):
        doc = await self._invoice()
        self.assertTrue(doc.einvoice_hybrid)
        await doc.update(einvoice_profile="Peppol BIS Billing 3.0")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertFalse(doc.einvoice_hybrid)
        self.assertIsNone(await doc._einvoice_hybrid_pdf())
