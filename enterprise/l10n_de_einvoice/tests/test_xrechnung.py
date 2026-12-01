# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""XRechnung 3.0 profile tests (Tier-2 national profile on the e-invoicing base).

Asserts the profile composes onto FinancialDocument, drives the XRechnung CustomizationID in
the generated UBL, and enforces the BR-DE national rules. Uses the same local invoice fixture
as the base einvoice tests — no external service.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_de_einvoice
"""

import re
from datetime import date

from lxml import etree

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.enterprise.einvoice.models._ubl import build_ubl, _CBC, _CAC
from fullfinity.enterprise.einvoice.models._cii import FACTURX_EN16931_GUIDELINE_ID, _RAM
from fullfinity.enterprise.l10n_de_einvoice.models.xrechnung import XRECHNUNG_CUSTOMIZATION_ID

_NS = {"cbc": _CBC, "cac": _CAC}


class TestXRechnung(TestCase):
    async def _invoice(self, *, complete_de=True):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Country = get_model("Country")
        Tax = get_model("Tax")
        Journal = get_model("Journal")
        FinancialDocument = get_model("FinancialDocument")

        country = await Country.filter(code="DEU").first()
        eur = await Currency.filter(name="EUR").first() or (await Currency.create(name="EUR", active=True))[0]
        company = await Company.filter().first()
        await company.update(
            country=country.id, tax_number="DE123456789", legal_form="GmbH",
            peppol_endpoint_id="DE123456789", peppol_scheme="9930",
            street="Hauptstrasse 1", city="Berlin", zip="10115",
            phone="+49 30 12345" if complete_de else None,
            email="billing@example.de" if complete_de else None,
            iban="DE89370400440532013000" if complete_de else None,
        )
        contact = (await Contact.create(
            name="Kunde GmbH", tax_number="DE987654321",
            peppol_endpoint_id="DE987654321", peppol_scheme="9930",
            street="Marktplatz 2", city="Munich", zip="80331", country=country.id,
        ))[0]
        tax = (await Tax.create(
            name="VAT 19%", rate=19.0, computation_method="Exclusive",
            applies_on="Sale", vat_category="Standard Rate",
        ))[0]
        # A real tax carries distribution lines (which account its amount posts to); without
        # them the tax-breakdown compute raises. Mirror invoicing's own taxes.
        Account = get_model("Account")
        TaxDistribution = get_model("TaxDistribution")
        _tp = await Account.resolve_role("tax_payable", company_id=company.id, required=True)
        _tr = await Account.resolve_role("tax_refund", company_id=company.id, required=True)
        await TaxDistribution.create(tax=tax.id, account=_tp.id, refund_account=_tr.id, percentage=100.0)
        journal = await Journal.filter().first()
        # A euro invoice needs a rate on file unless the company already keeps euros; this
        # passed in the full suite and failed run on its own (as the einvoice tests did).
        CurrencyRate = get_model("CurrencyRate")
        if await CurrencyRate.get_rate(eur.id, company.id, date(2026, 3, 1)) is None:
            await CurrencyRate.create(currency=eur.id, company=company.id, date=date(2026, 1, 1), rate=1.0)
        doc = (await FinancialDocument.create(
            type="Customer Invoice", contact=contact.id, company=company.id, journal=journal.id,
            currency=eur.id, date=date(2026, 3, 1), due_date=date(2026, 3, 31),
            reference="991-12345-67" if complete_de else None,  # Leitweg-ID
            einvoice_profile="XRechnung 3.0",
        ))[0]
        await doc.update(lines=[["create", {"description": "Widget", "quantity": 2.0, "unit_price": 100.0,
                                       "taxes": [["set", [tax.id]]]}]])
        return await FinancialDocument.filter(id=doc.id).first()

    async def test_profile_choice_present(self):
        self.assertIn("XRechnung 3.0", get_model("FinancialDocument")._fields["einvoice_profile"].choices)

    async def test_customization_id_is_xrechnung(self):
        """The identifier the KoSIT configuration matches an XRechnung 3.0.x document by —
        the earlier `urn:xoev-de:kosit:standard:xrechnung_3.0` matched no scenario, so every
        document was rejected unread."""
        doc = await self._invoice()
        root = etree.fromstring(await build_ubl(doc))
        cid = root.xpath("//cbc:CustomizationID", namespaces=_NS)[0].text
        self.assertEqual(cid, "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0")
        self.assertEqual(cid, XRECHNUNG_CUSTOMIZATION_ID)

    async def test_xrechnung_cii_and_zugferd_profiles(self):
        """XRechnung in its CII syntax carries the XRechnung guideline; ZUGFeRD the EN 16931
        guideline of Factur-X/ZUGFeRD and a hybrid PDF."""
        FinancialDocument = get_model("FinancialDocument")
        choices = FinancialDocument._fields["einvoice_profile"].choices
        self.assertIn("XRechnung 3.0 (CII)", choices)
        self.assertIn("ZUGFeRD (EN 16931)", choices)
        doc = await self._invoice()
        guideline = "//ram:GuidelineSpecifiedDocumentContextParameter/ram:ID"
        ns = {"ram": _RAM}

        await doc.update(einvoice_profile="XRechnung 3.0 (CII)")
        doc = await FinancialDocument.filter(id=doc.id).first()
        xml_text, fmt = await doc._einvoice_render()
        root = etree.fromstring(xml_text.encode())
        self.assertEqual(root.xpath(guideline, namespaces=ns)[0].text, XRECHNUNG_CUSTOMIZATION_ID)
        self.assertEqual(fmt, "XRechnung 3.0 (CII)")
        self.assertFalse(doc.einvoice_hybrid)
        self.assertEqual(await doc._einvoice_profile_validation(), [])

        await doc.update(einvoice_profile="ZUGFeRD (EN 16931)")
        doc = await FinancialDocument.filter(id=doc.id).first()
        xml_text, _fmt = await doc._einvoice_render()
        root = etree.fromstring(xml_text.encode())
        self.assertEqual(root.xpath(guideline, namespaces=ns)[0].text, FACTURX_EN16931_GUIDELINE_ID)
        self.assertTrue(doc.einvoice_hybrid)
        self.assertEqual(await doc._einvoice_hybrid_level(), "EN 16931")

    async def test_a_credit_note_keeps_the_leitweg_id(self):
        """The reversal used to overwrite the Reference with "Reversal of …", so an XRechnung
        credit note to an authority lost its Leitweg-ID (BT-10) — the routing key — while
        still passing validation."""
        FinancialDocument = get_model("FinancialDocument")
        doc = await self._invoice()
        await doc.post()
        await doc.action_create_reversal()
        credit = await FinancialDocument.filter(source_document=doc.number, type="Credit Note").first()
        self.assertEqual(credit.reference, "991-12345-67")
        root = etree.fromstring(await build_ubl(credit))
        self.assertEqual(root.xpath("//cbc:BuyerReference", namespaces=_NS)[0].text, "991-12345-67")
        self.assertEqual(root.xpath("//cac:BillingReference//cbc:ID", namespaces=_NS)[0].text, doc.number)

    async def test_payment_means_and_contact_emitted(self):
        doc = await self._invoice()
        root = etree.fromstring(await build_ubl(doc))
        # IBAN payment means
        iban = root.xpath("//cac:PaymentMeans//cac:PayeeFinancialAccount/cbc:ID", namespaces=_NS)
        self.assertEqual(iban[0].text, "DE89370400440532013000")
        # seller contact
        email = root.xpath("//cac:AccountingSupplierParty//cac:Contact/cbc:ElectronicMail", namespaces=_NS)
        self.assertEqual(email[0].text, "billing@example.de")

    async def test_br_de_validation_passes_when_complete(self):
        doc = await self._invoice(complete_de=True)
        self.assertEqual(await doc._einvoice_profile_validation(), [])

    async def test_br_de_flags_missing_leitweg_and_iban(self):
        doc = await self._invoice(complete_de=False)
        errors = await doc._einvoice_profile_validation()
        self.assertTrue(any("Leitweg-ID" in e for e in errors), errors)
        self.assertTrue(any("IBAN" in e for e in errors), errors)
        self.assertTrue(any("email" in e for e in errors), errors)

    async def test_base_profile_still_peppol(self):
        # A document left on the base profile keeps the Peppol customization.
        doc = await self._invoice()
        await doc.update(einvoice_profile="Peppol BIS Billing 3.0")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        root = etree.fromstring(await build_ubl(doc))
        cid = root.xpath("//cbc:CustomizationID", namespaces=_NS)[0].text
        self.assertIn("peppol.eu", cid)


# ---------------------------------------------------------------------------------------------
# The BR-DE national rules (KoSIT XRechnung Schematron v2.6.0, XRechnung 3.0.2) — see `_br_de`
# for how each one is met.
# ---------------------------------------------------------------------------------------------

_CII_NS = {"rsm": "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100", "ram": _RAM,
           "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100",
           "qdt": "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"}
_UBL_INV = "/*[local-name()='Invoice' or local-name()='CreditNote']"
_HTA = "/rsm:CrossIndustryInvoice/rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeAgreement"
_HTS = "/rsm:CrossIndustryInvoice/rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement"
_HTD = "/rsm:CrossIndustryInvoice/rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeDelivery"

# The KoSIT assertions the generator guarantees, as XPath 1.0 over the generated document —
# (rule, test) pairs that must each be true. Taken from the rule files' `test` attributes.
_UBL_ASSERTS = [
    ("BR-DE-1", f"boolean({_UBL_INV}/cac:PaymentMeans)"),
    ("BR-DE-2", f"boolean({_UBL_INV}/cac:AccountingSupplierParty/cac:Party/cac:Contact)"),
    ("BR-DE-3", f"normalize-space({_UBL_INV}/cac:AccountingSupplierParty/cac:Party/cac:PostalAddress/cbc:CityName) != ''"),
    ("BR-DE-4", f"normalize-space({_UBL_INV}/cac:AccountingSupplierParty/cac:Party/cac:PostalAddress/cbc:PostalZone) != ''"),
    ("BR-DE-5", f"normalize-space({_UBL_INV}/cac:AccountingSupplierParty/cac:Party/cac:Contact/cbc:Name) != ''"),
    ("BR-DE-6", f"normalize-space({_UBL_INV}/cac:AccountingSupplierParty/cac:Party/cac:Contact/cbc:Telephone) != ''"),
    ("BR-DE-7", f"normalize-space({_UBL_INV}/cac:AccountingSupplierParty/cac:Party/cac:Contact/cbc:ElectronicMail) != ''"),
    ("BR-DE-8", f"normalize-space({_UBL_INV}/cac:AccountingCustomerParty/cac:Party/cac:PostalAddress/cbc:CityName) != ''"),
    ("BR-DE-9", f"normalize-space({_UBL_INV}/cac:AccountingCustomerParty/cac:Party/cac:PostalAddress/cbc:PostalZone) != ''"),
    ("BR-DE-10", f"not({_UBL_INV}/cac:Delivery/cac:DeliveryLocation/cac:Address) or normalize-space({_UBL_INV}/cac:Delivery/cac:DeliveryLocation/cac:Address/cbc:CityName) != ''"),
    ("BR-DE-11", f"not({_UBL_INV}/cac:Delivery/cac:DeliveryLocation/cac:Address) or normalize-space({_UBL_INV}/cac:Delivery/cac:DeliveryLocation/cac:Address/cbc:PostalZone) != ''"),
    ("BR-DE-14", f"not({_UBL_INV}/cac:TaxTotal/cac:TaxSubtotal[not(normalize-space(cac:TaxCategory/cbc:Percent))])"),
    ("BR-DE-15", f"normalize-space({_UBL_INV}/cbc:BuyerReference) != ''"),
    ("BR-DE-16", f"normalize-space({_UBL_INV}/cac:AccountingSupplierParty/cac:Party/cac:PartyTaxScheme/cbc:CompanyID) != ''"),
    ("BR-DE-17", f"contains(' 326 380 384 389 381 875 876 877 ', concat(' ', normalize-space({_UBL_INV}/cbc:InvoiceTypeCode | {_UBL_INV}/cbc:CreditNoteTypeCode), ' '))"),
    ("BR-DE-21", f"{_UBL_INV}/cbc:CustomizationID = '{XRECHNUNG_CUSTOMIZATION_ID}'"),
    ("BR-DE-23-a", f"not({_UBL_INV}/cac:PaymentMeans[cbc:PaymentMeansCode='58' or cbc:PaymentMeansCode='30'][not(cac:PayeeFinancialAccount)])"),
    ("BR-DE-23-b", f"not({_UBL_INV}/cac:PaymentMeans[cbc:PaymentMeansCode='58' or cbc:PaymentMeansCode='30'][cac:CardAccount or cac:PaymentMandate])"),
    ("BR-DE-TMP-32", f"boolean({_UBL_INV}/cac:Delivery/cbc:ActualDeliveryDate | {_UBL_INV}/cac:InvoicePeriod)"),
    ("PEPPOL-EN16931-R001", f"normalize-space({_UBL_INV}/cbc:ProfileID) != ''"),
]
_CII_ASSERTS = [
    ("BR-DE-1", f"boolean({_HTS}/ram:SpecifiedTradeSettlementPaymentMeans)"),
    ("BR-DE-2", f"boolean({_HTA}/ram:SellerTradeParty/ram:DefinedTradeContact)"),
    ("BR-DE-3", f"normalize-space({_HTA}/ram:SellerTradeParty/ram:PostalTradeAddress/ram:CityName) != ''"),
    ("BR-DE-4", f"normalize-space({_HTA}/ram:SellerTradeParty/ram:PostalTradeAddress/ram:PostcodeCode) != ''"),
    ("BR-DE-5", f"normalize-space({_HTA}/ram:SellerTradeParty/ram:DefinedTradeContact/ram:PersonName) != ''"),
    ("BR-DE-6", f"normalize-space({_HTA}/ram:SellerTradeParty/ram:DefinedTradeContact/ram:TelephoneUniversalCommunication/ram:CompleteNumber) != ''"),
    ("BR-DE-7", f"normalize-space({_HTA}/ram:SellerTradeParty/ram:DefinedTradeContact/ram:EmailURIUniversalCommunication/ram:URIID) != ''"),
    ("BR-DE-8", f"normalize-space({_HTA}/ram:BuyerTradeParty/ram:PostalTradeAddress/ram:CityName) != ''"),
    ("BR-DE-9", f"normalize-space({_HTA}/ram:BuyerTradeParty/ram:PostalTradeAddress/ram:PostcodeCode) != ''"),
    ("BR-DE-10", f"not({_HTD}/ram:ShipToTradeParty/ram:PostalTradeAddress) or normalize-space({_HTD}/ram:ShipToTradeParty/ram:PostalTradeAddress/ram:CityName) != ''"),
    ("BR-DE-11", f"not({_HTD}/ram:ShipToTradeParty/ram:PostalTradeAddress) or normalize-space({_HTD}/ram:ShipToTradeParty/ram:PostalTradeAddress/ram:PostcodeCode) != ''"),
    ("BR-DE-14", f"not({_HTS}/ram:ApplicableTradeTax[not(normalize-space(ram:RateApplicablePercent))])"),
    ("BR-DE-15", f"normalize-space({_HTA}/ram:BuyerReference) != ''"),
    ("BR-DE-16", f"normalize-space({_HTA}/ram:SellerTradeParty/ram:SpecifiedTaxRegistration/ram:ID[@schemeID='VA' or @schemeID='FC']) != ''"),
    ("BR-DE-17", "contains(' 326 380 384 389 381 875 876 877 ', concat(' ', normalize-space(/rsm:CrossIndustryInvoice/rsm:ExchangedDocument/ram:TypeCode), ' '))"),
    ("BR-DE-21", f"/rsm:CrossIndustryInvoice/rsm:ExchangedDocumentContext/ram:GuidelineSpecifiedDocumentContextParameter/ram:ID = '{XRECHNUNG_CUSTOMIZATION_ID}'"),
    ("BR-DE-23-a", f"not({_HTS}/ram:SpecifiedTradeSettlementPaymentMeans[ram:TypeCode='58' or ram:TypeCode='30'][not(ram:PayeePartyCreditorFinancialAccount)])"),
    ("BR-DE-23-b", f"not({_HTS}/ram:SpecifiedTradeSettlementPaymentMeans/ram:ApplicableTradeSettlementFinancialCard) and not({_HTS}/ram:SpecifiedTradePaymentTerms/ram:DirectDebitMandateID) and not({_HTS}/ram:CreditorReferenceID)"),
    ("BR-DE-TMP-32", f"boolean({_HTD}/ram:ActualDeliverySupplyChainEvent/ram:OccurrenceDateTime | {_HTS}/ram:BillingSpecifiedPeriod)"),
    ("BR-TMP-7", "not(//udt:DateTimeString[@format != '102' or string-length(normalize-space(.)) != 8])"),
    ("PEPPOL-EN16931-R001", "normalize-space(/rsm:CrossIndustryInvoice/rsm:ExchangedDocumentContext/ram:BusinessProcessSpecifiedDocumentContextParameter/ram:ID) != ''"),
]


class TestBrDeRules(TestCase):
    """Every BR-DE rule that depends on the user's data: a complete document passes, each
    violation is reported naming the field to fill, and the generated XRechnung — in both
    syntaxes — satisfies the KoSIT assertions the generator guarantees."""

    def _assert_kosit(self, root, asserts, ns):
        failed = [rule for rule, test in asserts if not root.xpath(test, namespaces=ns)]
        self.assertEqual(failed, [], "KoSIT assertions failed")

    def _assert_no_empty_elements(self, root):
        """PEPPOL-EN16931-R008 (imported by XRechnung): no element without content."""
        empty = [el.tag for el in root.iter() if len(el) == 0 and not (el.text or "").strip()]
        self.assertEqual(empty, [])

    _invoice = TestXRechnung._invoice

    async def _br_de(self, doc):
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        return [e for e in await doc._einvoice_profile_validation() if "BR-DE" in e]

    async def _with_delivery_address(self, doc, **address):
        Contact = get_model("Contact")
        country = await get_model("Country").filter(code="DEU").first()
        vals = {"name": "Lager Nord", "street": "Hafenweg 5", "city": "Hamburg", "zip": "20457", "country": country.id}
        vals.update(address)
        delivery = (await Contact.create(**vals))[0]
        await doc.update(delivery_address=delivery.id)
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    async def _with_terms(self, doc, description):
        terms = (await get_model("PaymentTerm").create(name="30 Tage netto", description=description))[0]
        await doc.update(payment_terms=terms.id)
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    async def test_each_violation_names_the_field_to_fill(self):
        cases = [
            ("BR-DE-3", "City", lambda d: d.company.update(city=None)),
            ("BR-DE-4", "Zip", lambda d: d.company.update(zip=None)),
            ("BR-DE-6", "Phone", lambda d: d.company.update(phone=None)),
            ("BR-DE-27", "Phone", lambda d: d.company.update(phone="ext. 7")),
            ("BR-DE-7", "Email", lambda d: d.company.update(email=None)),
            ("BR-DE-28", "Email", lambda d: d.company.update(email="billing@example")),
            ("BR-DE-1", "IBAN", lambda d: d.company.update(iban=None)),
            ("BR-DE-19", "IBAN", lambda d: d.company.update(iban="DE89370400440532013001")),
            ("BR-DE-8", "City", lambda d: d.contact.update(city=None)),
            ("BR-DE-9", "Zip", lambda d: d.contact.update(zip=None)),
            ("BR-DE-15", "Reference", lambda d: d.update(reference=None)),
        ]
        for rule, label, mutate in cases:
            doc = await self._invoice()
            await doc.fetch_related("company", "contact")
            await mutate(doc)
            errors = await self._br_de(doc)
            self.assertEqual(len(errors), 1, (rule, errors))
            self.assertIn(f"({rule})", errors[0])
            self.assertIn(label, errors[0], rule)

    async def test_a_delivery_address_needs_its_city_and_post_code(self):
        doc = await self._invoice()
        doc = await self._with_delivery_address(doc)
        self.assertEqual(await self._br_de(doc), [])
        for rule, label, vals in (("BR-DE-10", "City", {"city": None}), ("BR-DE-11", "Zip", {"zip": None})):
            await doc.fetch_related("delivery_address")
            await doc.delivery_address.update(**vals)
            errors = await self._br_de(doc)
            self.assertTrue(any(f"({rule})" in e and label in e and "Lager Nord" in e for e in errors), (rule, errors))
            await doc.delivery_address.update(city="Hamburg", zip="20457")

    async def test_a_seller_without_vat_id_or_tax_number_is_refused(self):
        """BR-DE-16 — the EN 16931 rules already demand the seller's VAT ID or tax number for
        any taxed supply, naming both fields."""
        doc = await self._invoice()
        await doc.fetch_related("company")
        await doc.company.update(tax_number=None, local_tax_number=None)
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        errors = await doc._einvoice_all_errors()
        self.assertTrue(any("Tax ID" in e and "Local Tax Number" in e for e in errors), errors)

    async def test_cash_discount_lines_follow_the_skonto_syntax(self):
        """BR-DE-18: a payment terms line starting with # is a Skonto line in the exact
        syntax; a well-formed one goes out on its own line, followed by a line break."""
        doc = await self._invoice()
        doc = await self._with_terms(doc, "#skonto#tage=14#prozent=2#")
        errors = await self._br_de(doc)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("(BR-DE-18)", errors[0])
        self.assertIn("#SKONTO#TAGE=14#PROZENT=2.00#", errors[0])

        doc = await self._with_terms(doc, "#SKONTO#TAGE=14#PROZENT=2.00#\n#SKONTO#TAGE=7#PROZENT=3.00#BASISBETRAG=100.00#")
        self.assertEqual(await self._br_de(doc), [])
        root = etree.fromstring(await build_ubl(doc))
        note = root.xpath("//cac:PaymentTerms/cbc:Note", namespaces=_NS)[0].text
        self.assertEqual(
            note, "30 Tage netto\n#SKONTO#TAGE=14#PROZENT=2.00#\n#SKONTO#TAGE=7#PROZENT=3.00#BASISBETRAG=100.00#\n"
        )
        await doc.update(einvoice_profile="XRechnung 3.0 (CII)")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        xml_text, _fmt = await doc._einvoice_render()
        cii = etree.fromstring(xml_text.encode())
        self.assertEqual(cii.xpath(f"{_HTS}/ram:SpecifiedTradePaymentTerms/ram:Description", namespaces=_CII_NS)[0].text, note)

        # Free text with no # line is not a Skonto statement and stays on one line.
        doc = await self._with_terms(doc, "Zahlbar innerhalb von 30 Tagen")
        self.assertEqual(await self._br_de(doc), [])

    async def test_the_kosit_iban_check(self):
        from fullfinity.enterprise.l10n_de_einvoice.models._br_de import iban_is_valid

        self.assertTrue(iban_is_valid("DE89370400440532013000"))
        self.assertTrue(iban_is_valid("DE89 3704 0044 0532 0130 00"))
        self.assertFalse(iban_is_valid("DE89370400440532013001"))  # check digits
        self.assertFalse(iban_is_valid("de89370400440532013000"))  # country in capitals
        self.assertFalse(iban_is_valid(""))

    async def test_generated_ubl_satisfies_the_br_de_rules(self):
        doc = await self._invoice()
        doc = await self._with_delivery_address(doc)
        doc = await self._with_terms(doc, "#SKONTO#TAGE=10#PROZENT=2.00#")
        await doc.post()
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertEqual(await doc._einvoice_all_errors(), [])
        root = etree.fromstring(await build_ubl(doc))
        self._assert_kosit(root, _UBL_ASSERTS, _NS)
        self._assert_no_empty_elements(root)
        # BR-TMP-6: dates as YYYY-MM-DD.
        for el in root.xpath("//cbc:IssueDate | //cbc:DueDate | //cbc:ActualDeliveryDate", namespaces=_NS):
            self.assertTrue(re.match(r"^\d{4}-\d{2}-\d{2}$", el.text), el.text)
        # A credit note to the same authority keeps them too (and names the invoice, BG-3).
        await doc.action_create_reversal()
        credit = await get_model("FinancialDocument").filter(source_document=doc.number, type="Credit Note").first()
        credit_root = etree.fromstring(await build_ubl(credit))
        self._assert_kosit(credit_root, _UBL_ASSERTS, _NS)
        self._assert_no_empty_elements(credit_root)

    async def test_generated_cii_satisfies_the_br_de_rules(self):
        doc = await self._invoice()
        doc = await self._with_delivery_address(doc)
        await doc.update(einvoice_profile="XRechnung 3.0 (CII)")
        await doc.post()
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertEqual(await doc._einvoice_all_errors(), [])
        xml_text, _fmt = await doc._einvoice_render()
        root = etree.fromstring(xml_text.encode())
        self._assert_kosit(root, _CII_ASSERTS, _CII_NS)

    async def test_a_blank_seller_street_writes_no_empty_element(self):
        """PEPPOL-EN16931-R008: the street is optional; left blank it is omitted, never
        written empty."""
        doc = await self._invoice()
        await doc.fetch_related("company")
        await doc.company.update(street=None)
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath("//cac:AccountingSupplierParty//cbc:StreetName", namespaces=_NS), [])
        self._assert_no_empty_elements(root)
