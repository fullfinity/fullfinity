# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""E-invoicing Tier-1 tests: field surface, EN 16931 validation, and the UBL generator.

Builds a realistic (draft) customer invoice and asserts the generated Peppol BIS Billing 3.0
XML — parties, per-category tax breakdown, monetary totals, and lines. Transmission is not
exercised (no Access Point provider in the base); the provider seam is asserted to raise.

Run with:
    ./fullfinity-server -c config.yaml test --module einvoice
"""

from datetime import date

from lxml import etree

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, as_company
from fullfinity.engine.exceptions import UserError

from fullfinity.enterprise.einvoice.models._ubl import (
    build_ubl, VAT_CATEGORY_CODE, CUSTOMIZATION_ID, DOC_FORMAT, _CBC, _CAC,
)
from fullfinity.enterprise.einvoice.models._validation import validate_document

_NS = {"cbc": _CBC, "cac": _CAC}


class TestEInvoice(TestCase):
    async def _build_invoice(self, *, buyer_peppol=True, with_tax=True, lines=None, inclusive=False):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Country = get_model("Country")
        Tax = get_model("Tax")
        TaxDistribution = get_model("TaxDistribution")
        Account = get_model("Account")
        Journal = get_model("Journal")
        FinancialDocument = get_model("FinancialDocument")

        # The real country record, as an install has it: its code is alpha-3 ("DEU"). A
        # stand-in created with code "DE" hid that the e-invoice stated "DEU" (BR-CL-14).
        country = await Country.filter(code="DEU").first()
        eur = await Currency.filter(name="EUR").first()
        if not eur:
            eur = (await Currency.create(name="EUR", active=True))[0]

        company = await Company.filter().first()
        await company.update(
            country=country.id, tax_number="DE123456789",
            peppol_endpoint_id="DE123456789", peppol_scheme="9930",
            street="Hauptstrasse 1", city="Berlin", zip="10115",
        )
        contact = (
            await Contact.create(
                name="Kunde GmbH", tax_number="DE987654321",
                peppol_endpoint_id="DE987654321" if buyer_peppol else None,
                peppol_scheme="9930" if buyer_peppol else None,
                street="Marktplatz 2", city="Munich", zip="80331", country=country.id,
            )
        )[0]

        tax = (
            await Tax.create(
                name="VAT 19%", rate=19.0, computation_method="Inclusive" if inclusive else "Exclusive",
                applies_on="Sale", vat_category="Standard Rate",
            )
        )[0]
        # A real tax carries distribution lines (which account its amount posts to);
        # without them the tax breakdown can't be computed. Mirror how invoicing's own
        # taxes are built rather than leaving a bare, un-postable tax.
        tax_account = await Account.resolve_role("tax_payable", company_id=company.id, required=True)
        refund_account = await Account.resolve_role("tax_refund", company_id=company.id, required=True)
        await TaxDistribution.create(
            tax=tax.id, account=tax_account.id, refund_account=refund_account.id, percentage=100.0
        )
        journal = await Journal.filter().first()
        # The invoice is in euros: make sure a rate answers for its date, or creating it
        # depends on some other module having left one on file (it passed in the full suite
        # and failed on its own). Only when none does — a second rate on the same day is
        # refused, and the company's own currency needs none.
        CurrencyRate = get_model("CurrencyRate")
        if await CurrencyRate.get_rate(eur.id, company.id, date(2026, 3, 1)) is None:
            await CurrencyRate.create(currency=eur.id, company=company.id, date=date(2026, 1, 1), rate=1.0)

        doc = (
            await FinancialDocument.create(
                type="Customer Invoice", contact=contact.id, company=company.id,
                journal=journal.id, currency=eur.id, date=date(2026, 3, 1), due_date=date(2026, 3, 31),
            )
        )[0]
        commands = []
        for line in lines or [{"description": "Widget", "quantity": 2.0, "unit_price": 100.0}]:
            line = dict(line)
            if with_tax:
                line["taxes"] = [["set", [tax.id]]]
            commands.append(["create", line])
        await doc.update(lines=commands)
        # A number, because EN16931 BR-02 requires one and a document only earns it at
        # posting. The draft used to carry the literal "Draft", which satisfied the check
        # without being a number — so this suite was validating an unnumbered invoice as
        # complete. An unposted document now has none, and BR-02 correctly says so.
        await doc.update(number="RE-2026-0001")
        return await FinancialDocument.filter(id=doc.id).first()

    async def test_fields_exist(self):
        self.assertIn("vat_category", get_model("Tax")._fields)
        self.assertIn("exemption_reason", get_model("Tax")._fields)
        for m in ("Company", "Contact"):
            self.assertIn("peppol_endpoint_id", get_model(m)._fields)
            self.assertIn("peppol_scheme", get_model(m)._fields)
        for f in ("einvoice_state", "einvoice_xml", "einvoice_format", "einvoice_message_id"):
            self.assertIn(f, get_model("FinancialDocument")._fields)

    async def test_vat_category_code_mapping(self):
        self.assertEqual(VAT_CATEGORY_CODE["Standard Rate"], "S")
        self.assertEqual(VAT_CATEGORY_CODE["Reverse Charge"], "AE")
        self.assertEqual(VAT_CATEGORY_CODE["Exempt"], "E")

    async def test_validation_passes_for_complete_invoice(self):
        doc = await self._build_invoice()
        self.assertEqual(await validate_document(doc), [])

    async def test_validation_flags_missing_buyer_endpoint(self):
        doc = await self._build_invoice(buyer_peppol=False)
        errors = await validate_document(doc)
        self.assertTrue(any("Buyer Peppol endpoint" in e for e in errors), errors)

    async def test_validation_flags_missing_tax(self):
        doc = await self._build_invoice(with_tax=False)
        errors = await validate_document(doc)
        self.assertTrue(any("no tax category" in e for e in errors), errors)

    async def test_ubl_structure_and_totals(self):
        doc = await self._build_invoice()
        xml = await build_ubl(doc)
        root = etree.fromstring(xml)

        def txt(xpath):
            r = root.xpath(xpath, namespaces=_NS)
            return r[0].text if r else None

        # Peppol BIS identifiers + parties
        self.assertEqual(txt("//cbc:CustomizationID"), CUSTOMIZATION_ID)
        self.assertEqual(txt("//cbc:DocumentCurrencyCode"), "EUR")
        self.assertEqual(txt("//cac:AccountingSupplierParty//cac:PartyName/cbc:Name"), "My Company")
        self.assertEqual(txt("//cac:AccountingCustomerParty//cac:PartyName/cbc:Name"), "Kunde GmbH")
        # Supplier endpoint carries the scheme
        ep = root.xpath("//cac:AccountingSupplierParty//cbc:EndpointID", namespaces=_NS)[0]
        self.assertEqual(ep.get("schemeID"), "9930")

        # 2 x 100 = 200 net; 19% = 38 tax; 238 gross
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:LineExtensionAmount"), "200.00")
        self.assertEqual(txt("//cac:TaxTotal/cbc:TaxAmount"), "38.00")
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount"), "238.00")
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:PayableAmount"), "238.00")

        # One subtotal, category S at 19%
        subtotals = root.xpath("//cac:TaxTotal/cac:TaxSubtotal", namespaces=_NS)
        self.assertEqual(len(subtotals), 1)
        self.assertEqual(txt("//cac:TaxTotal/cac:TaxSubtotal/cac:TaxCategory/cbc:ID"), "S")

        # One invoice line
        self.assertEqual(len(root.xpath("//cac:InvoiceLine", namespaces=_NS)), 1)

    async def test_the_reported_tax_is_what_the_invoice_charges(self):
        """Ten 0.03 lines at 19% charge 0.01 tax each — 0.10, what the invoice totals and
        the books record. Re-levying on the category (0.30 × 19% = 0.06) asked the buyer
        for 0.36 against a 0.40 invoice."""
        doc = await self._build_invoice(
            lines=[{"description": f"Pin {n}", "quantity": 1.0, "unit_price": 0.03} for n in range(10)]
        )
        root = etree.fromstring(await build_ubl(doc))

        def txt(xpath):
            return root.xpath(xpath, namespaces=_NS)[0].text

        self.assertEqual(txt("//cac:TaxTotal/cbc:TaxAmount"), "0.10")
        self.assertEqual(txt("//cac:TaxTotal/cac:TaxSubtotal/cbc:TaxAmount"), "0.10")
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:PayableAmount"), f"{doc.total_amount:.2f}")
        self.assertEqual(f"{doc.total_amount:.2f}", "0.40")

    async def test_the_line_price_is_the_net_unit_price(self):
        """3 × 119 incl. 19%, less 10%: net 270.00, so the item net price is 90.00 —
        not the entered 119, which holds the tax and is before the discount."""
        doc = await self._build_invoice(
            inclusive=True,
            lines=[{"description": "Widget", "quantity": 3.0, "unit_price": 119.0, "discount": 10.0}],
        )
        root = etree.fromstring(await build_ubl(doc))

        def txt(xpath):
            return root.xpath(xpath, namespaces=_NS)[0].text

        self.assertEqual(txt("//cac:InvoiceLine/cbc:LineExtensionAmount"), "270.00")
        self.assertEqual(txt("//cac:InvoiceLine/cac:Price/cbc:PriceAmount"), "90.00")
        self.assertEqual(txt("//cac:TaxTotal/cbc:TaxAmount"), "51.30")
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:PayableAmount"), "321.30")

    async def test_credit_note_uses_creditnote_root(self):
        doc = await self._build_invoice()
        await doc.update(type="Credit Note")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        xml = await build_ubl(doc)
        root = etree.fromstring(xml)
        self.assertTrue(root.tag.endswith("}CreditNote"))
        self.assertEqual(len(root.xpath("//cac:CreditNoteLine", namespaces=_NS)), 1)

    async def test_credit_note_references_the_invoice_it_corrects(self):
        """BT-25/BT-26: a credit note names the invoice it reverses, with that invoice's date."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._build_invoice()
        await invoice.update(number="RE-2026-0100")
        note = await self._build_invoice()
        await note.update(type="Credit Note", number="CN-2026-0001", source_document=invoice.number)
        note = await FinancialDocument.filter(id=note.id).first()
        root = etree.fromstring(await build_ubl(note))
        ref = root.xpath("//cac:BillingReference/cac:InvoiceDocumentReference", namespaces=_NS)
        self.assertEqual(len(ref), 1)
        self.assertEqual(ref[0].xpath("cbc:ID", namespaces=_NS)[0].text, "RE-2026-0100")
        self.assertEqual(ref[0].xpath("cbc:IssueDate", namespaces=_NS)[0].text, "2026-03-01")
        # An invoice carries none.
        root = etree.fromstring(await build_ubl(invoice))
        self.assertEqual(root.xpath("//cac:BillingReference", namespaces=_NS), [])

    async def test_a_line_with_two_taxes_is_refused(self):
        """A line states one VAT category and rate; with two taxes the first one's rate
        would be printed over the sum of both."""
        Tax = get_model("Tax")
        doc = await self._build_invoice()
        Account = get_model("Account")
        extra = (await Tax.create(name="Eco levy 2%", rate=2.0, applies_on="Sale"))[0]
        await doc.fetch_related("company")
        await get_model("TaxDistribution").create(
            tax=extra.id, percentage=100.0,
            account=(await Account.resolve_role("tax_payable", company_id=doc.company.id, required=True)).id,
            refund_account=(await Account.resolve_role("tax_refund", company_id=doc.company.id, required=True)).id,
        )
        await doc.fetch_related("lines", "lines__taxes")
        line = doc.lines[0]
        await line.update(taxes=[["link", [extra.id]]])
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        errors = await validate_document(doc)
        self.assertTrue(any("more than one tax" in e for e in errors), errors)

    async def test_vendor_side_debit_note_is_not_einvoiced(self):
        """A Debit Note is the purchase-side refund against a vendor bill — the vendor is
        the seller, so it is not ours to issue as a seller's e-invoice."""
        doc = await self._build_invoice()
        await doc.update(type="Debit Note", state="Posted")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        with self.assertRaises(UserError):
            await doc.action_generate_einvoice()

    async def test_a_transmitted_einvoice_is_never_rebuilt_resent_or_cancelled(self):
        FinancialDocument = get_model("FinancialDocument")
        doc = await self._build_invoice()
        await doc.update(state="Posted", einvoice_state="Delivered", einvoice_xml="<Invoice/>")
        doc = await FinancialDocument.filter(id=doc.id).first()
        with self.assertRaises(UserError):
            await doc.action_generate_einvoice()
        with self.assertRaises(UserError):
            await doc.action_send_einvoice()
        with self.assertRaises(UserError):
            await doc.cancel()
        doc = await FinancialDocument.filter(id=doc.id).first()
        self.assertEqual(doc.state, "Posted")
        self.assertEqual(doc.einvoice_xml, "<Invoice/>")

    async def test_cancelling_discards_an_untransmitted_einvoice(self):
        """A generated-but-unsent e-invoice goes with the cancelled document, so a reset and
        re-post builds a fresh one instead of transmitting the stale XML."""
        FinancialDocument = get_model("FinancialDocument")
        doc = await self._build_invoice()
        await doc.update(state="Posted")
        doc = await FinancialDocument.filter(id=doc.id).first()
        await doc.action_generate_einvoice()
        doc = await FinancialDocument.filter(id=doc.id).first()
        self.assertEqual(doc.einvoice_state, "Generated")
        await doc.cancel()
        doc = await FinancialDocument.filter(id=doc.id).first()
        self.assertEqual(doc.state, "Cancelled")
        self.assertEqual(doc.einvoice_state, "Not Generated")
        self.assertFalse(doc.einvoice_xml)

    async def test_payment_id_is_the_document_number(self):
        """BT-83 is what the payer quotes; payments are matched on the invoice number, not
        on the buyer's own reference."""
        doc = await self._build_invoice()
        await doc.fetch_related("company")
        await doc.company.update(iban="DE89370400440532013000")
        await doc.update(reference="PO-778")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath("//cac:PaymentMeans/cbc:PaymentID", namespaces=_NS)[0].text, "RE-2026-0001")
        self.assertEqual(root.xpath("//cbc:BuyerReference", namespaces=_NS)[0].text, "PO-778")

    async def test_send_is_offered_only_with_an_enabled_access_point(self):
        """No Access Point ships, so Send E-Invoice could only ever raise. It is shown
        (`einvoice_can_send`) once the document's company has one enabled."""
        FinancialDocument = get_model("FinancialDocument")
        doc = await self._build_invoice()
        doc = await FinancialDocument.filter(id=doc.id).first()
        self.assertFalse(doc.einvoice_can_send)
        with as_company(doc.company_id):
            await get_model("Integration").create(
                name="Probe AP", integration_category="Accounting", provides=await get_model("Integration").provides_commands("e_invoicing"), enabled=True)
        doc = await FinancialDocument.filter(id=doc.id).first()
        self.assertTrue(doc.einvoice_can_send)

    async def test_provider_seam_raises(self):
        integ = (await get_model("Integration").create(name="Dummy AP"))[0]
        with self.assertRaises(NotImplementedError):
            await integ.send_einvoice(None, b"<x/>", DOC_FORMAT)

    async def test_generate_requires_posted(self):
        doc = await self._build_invoice()  # Draft
        with self.assertRaises(UserError):
            await doc.action_generate_einvoice()

    async def test_a_failed_rule_check_is_reported_and_kept_on_the_invoice(self):
        """Generating wrote the failures to `einvoice_error` and then RAISED — which rolls the
        request back, so the list the user was pointed at was never saved. It is a reported
        outcome now: the record keeps the list and the action returns it."""
        from unittest import mock

        FinancialDocument = get_model("FinancialDocument")
        doc = await self._build_invoice()
        await doc.update(state="Posted")
        doc = await FinancialDocument.filter(id=doc.id).first()

        async def failing(self):
            return ["BR-TEST: the buyer has no electronic address."]

        with mock.patch.object(FinancialDocument, "_einvoice_all_errors", failing):
            for action in ("action_generate_einvoice", "action_send_einvoice", "action_validate_einvoice"):
                await doc.update(einvoice_error=None)
                result = await getattr(doc, action)()  # each entry point, by name
                self.assertEqual(result["type"], "notify", action)
                self.assertEqual(result["color"], "red", action)
                stored = await FinancialDocument.filter(id=doc.id).first()
                self.assertIn("BR-TEST", stored.einvoice_error, action)
                self.assertNotEqual(stored.einvoice_state, "Sent", action)


    # -- Official-validator findings (tests/einvoice_validation.py), pinned ---------------

    async def _category_tax(self, name, category, reason=None, rate=0.0, inclusive=False):
        Tax, Account = get_model("Tax"), get_model("Account")
        tax = (await Tax.create(
            name=name, rate=rate, computation_method="Inclusive" if inclusive else "Exclusive",
            applies_on="Sale", vat_category=category, exemption_reason=reason,
        ))[0]
        company = await get_model("Company").filter().first()
        await get_model("TaxDistribution").create(
            tax=tax.id, percentage=100.0,
            account=(await Account.resolve_role("tax_payable", company_id=company.id, required=True)).id,
            refund_account=(await Account.resolve_role("tax_refund", company_id=company.id, required=True)).id,
        )
        return tax

    async def _with_tax(self, doc, tax):
        """The document with every line taxed by `tax` alone."""
        await doc.fetch_related("lines")
        for line in doc.lines:
            await line.update(taxes=[["set", [tax.id]]])
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    async def test_countries_are_iso_alpha_2(self):
        """BR-CL-14: Country.code holds alpha-3 ("DEU"); every syntax states "DE"."""
        from fullfinity.enterprise.einvoice.models._cii import build_cii, _RAM

        doc = await self._build_invoice()
        root = etree.fromstring(await build_ubl(doc))
        codes = {e.text for e in root.xpath("//cac:Country/cbc:IdentificationCode", namespaces=_NS)}
        self.assertEqual(codes, {"DE"})
        cii = etree.fromstring(await build_cii(doc))
        self.assertEqual({e.text for e in cii.iter(f"{{{_RAM}}}CountryID")}, {"DE"})

    async def test_a_negative_line_carries_its_sign_in_the_quantity(self):
        """BR-27: the item net price is never negative — a -100.00 discount line is
        -1 × 100.00, so quantity × price is still the line amount."""
        doc = await self._build_invoice(lines=[
            {"description": "Chair", "quantity": 2.0, "unit_price": 100.0},
            {"description": "Loyalty discount", "quantity": 1.0, "unit_price": -50.0},
        ])
        root = etree.fromstring(await build_ubl(doc))
        line = root.xpath("//cac:InvoiceLine[cac:Item/cbc:Name='Loyalty discount']", namespaces=_NS)[0]
        self.assertEqual(line.xpath("cbc:InvoicedQuantity", namespaces=_NS)[0].text, "-1")
        self.assertEqual(line.xpath("cbc:LineExtensionAmount", namespaces=_NS)[0].text, "-50.00")
        self.assertEqual(line.xpath("cac:Price/cbc:PriceAmount", namespaces=_NS)[0].text, "50.00")

    async def test_the_unit_is_the_uoms_unece_code(self):
        """BT-130: a quantity in kilograms goes out as KGM, not as "one" (C62); a unit with
        no code is refused before generating."""
        UoM = get_model("UoM")
        kg = await UoM.filter(identifier="uom_kg").first()
        self.assertEqual(kg.unece_code, "KGM")
        doc = await self._build_invoice(lines=[
            {"description": "Flour", "quantity": 25.0, "unit_price": 1.2, "uom": kg.id},
            {"description": "Service", "quantity": 1.0, "unit_price": 10.0},
        ])
        root = etree.fromstring(await build_ubl(doc))
        units = [q.get("unitCode") for q in root.xpath("//cbc:InvoicedQuantity", namespaces=_NS)]
        self.assertEqual(sorted(units), ["C62", "KGM"])
        await kg.update(unece_code=None)
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        errors = await validate_document(doc)
        self.assertTrue(any("UN/ECE" in e for e in errors), errors)

    async def test_intra_community_supply_states_delivery_country_and_date(self):
        """BR-IC-11/BR-IC-12: category K states when (BT-72) and to which country (BT-80)
        the goods went; with no separate delivery address, the buyer's."""
        from fullfinity.enterprise.einvoice.models._cii import build_cii, _RAM

        tax = await self._category_tax("IC 0%", "Intra-Community Supply", "Steuerfreie ig. Lieferung")
        doc = await self._with_tax(await self._build_invoice(), tax)
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath("//cac:Delivery/cbc:ActualDeliveryDate", namespaces=_NS)[0].text, "2026-03-01")
        self.assertEqual(
            root.xpath("//cac:Delivery/cac:DeliveryLocation/cac:Address/cac:Country/cbc:IdentificationCode",
                       namespaces=_NS)[0].text, "DE")
        cii = etree.fromstring(await build_cii(doc))
        ns = {"ram": _RAM}
        self.assertEqual(cii.xpath("//ram:ShipToTradeParty/ram:PostalTradeAddress/ram:CountryID", namespaces=ns)[0].text, "DE")
        self.assertEqual(len(cii.xpath("//ram:ActualDeliverySupplyChainEvent/ram:OccurrenceDateTime", namespaces=ns)), 1)

    async def test_zero_rated_states_no_exemption_reason(self):
        """BR-Z-10: zero rated is a rate, not an exemption — no BT-120, even when the tax
        carries a legal note; an exempt supply must state one (BR-E-10)."""
        zero = await self._category_tax("0% PV", "Zero Rated", "Nullsteuersatz (§ 12 Abs. 3 UStG)")
        doc = await self._with_tax(await self._build_invoice(), zero)
        self.assertEqual(await validate_document(doc), [])
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath("//cac:TaxSubtotal/cac:TaxCategory/cbc:ID", namespaces=_NS)[0].text, "Z")
        self.assertEqual(root.xpath("//cbc:TaxExemptionReason", namespaces=_NS), [])
        exempt = await self._category_tax("Exempt", "Exempt", "Steuerfrei § 4 Nr. 21 UStG")
        doc = await self._with_tax(doc, exempt)
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath("//cbc:TaxExemptionReason", namespaces=_NS)[0].text, "Steuerfrei § 4 Nr. 21 UStG")
        await exempt.update(exemption_reason=None)
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertTrue(any("exemption reason" in e for e in await validate_document(doc)))

    async def test_outside_scope_carries_no_vat_ids_and_no_line_rate(self):
        """BR-O-02/BR-O-05: an invoice outside the scope of VAT names no VAT identifiers and
        no line rate; the breakdown keeps its 0.00 rate (XRechnung BR-DE-14). Mixing it with
        taxed lines is refused (BR-O-11)."""
        out = await self._category_tax("Nicht steuerbar", "Outside Scope", "Nicht im Inland steuerbar (§ 3a UStG)")
        doc = await self._with_tax(await self._build_invoice(), out)
        # With no VAT identifier stated, the seller is identified by its registry (BR-CO-26).
        self.assertTrue(any("BR-CO-26" in e for e in await validate_document(doc)))
        await doc.fetch_related("company")
        await doc.company.update(company_registry="HRB 12345 B")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertEqual(await validate_document(doc), [])
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath("//cac:PartyTaxScheme", namespaces=_NS), [])
        self.assertEqual(root.xpath("//cac:ClassifiedTaxCategory/cbc:Percent", namespaces=_NS), [])
        self.assertEqual(root.xpath("//cac:TaxSubtotal/cac:TaxCategory/cbc:Percent", namespaces=_NS)[0].text, "0.00")
        await doc.fetch_related("lines")
        standard = (await get_model("Tax").filter(name="VAT 19%").all())[-1]
        await doc.update(lines=[["create", {"description": "Taxed", "quantity": 1.0, "unit_price": 10.0,
                                           "taxes": [["set", [standard.id]]]}]])
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertTrue(any("BR-O-11" in e for e in await validate_document(doc)))

    async def test_reverse_charge_needs_the_buyers_vat_number(self):
        """BR-AE-02: a reverse-charge invoice names the buyer's VAT identifier."""
        rc = await self._category_tax("RC", "Reverse Charge", "Steuerschuldnerschaft des Leistungsempfängers")
        doc = await self._with_tax(await self._build_invoice(), rc)
        self.assertEqual(await validate_document(doc), [])
        await doc.fetch_related("contact")
        await doc.contact.update(tax_number=None)
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertTrue(any("BR-AE-02" in e for e in await validate_document(doc)))

    async def test_foreign_currency_states_the_vat_in_the_company_currency(self):
        """BR-53: a USD invoice of a euro company carries TaxCurrencyCode EUR and the VAT in
        euros (BT-111) — the figure its books hold."""
        from datetime import date as _date

        FinancialDocument, Currency = get_model("FinancialDocument"), get_model("Currency")
        doc = await self._build_invoice()
        await doc.fetch_related("company", "company__currency")
        foreign = "USD" if doc.company.currency.name != "USD" else "GBP"
        cur = await Currency.filter(name=foreign).include_archived().first()
        await cur.update(active=True)
        CurrencyRate = get_model("CurrencyRate")
        await CurrencyRate.filter(currency=cur.id, company=doc.company_id).delete()
        await CurrencyRate.create(currency=cur.id, company=doc.company_id, date=_date(2026, 1, 1), rate=0.5)
        await doc.update(currency=cur.id, exchange_rate=0.5)
        doc = await FinancialDocument.filter(id=doc.id).first()
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath("//cbc:TaxCurrencyCode", namespaces=_NS)[0].text, doc.company.currency.name)
        totals = root.xpath("/*/cac:TaxTotal/cbc:TaxAmount", namespaces=_NS)
        self.assertEqual([(t_.get("currencyID"), t_.text) for t_ in totals],
                         [(foreign, "38.00"), (doc.company.currency.name, "19.00")])

    async def test_payment_terms_are_stated(self):
        """BT-20: the terms the document was raised on, beside the due date."""
        terms = await get_model("PaymentTerm").filter(identifier="payment_term_30_days").first()
        doc = await self._build_invoice()
        await doc.update(payment_terms=terms.id)
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        root = etree.fromstring(await build_ubl(doc))
        self.assertTrue(root.xpath("//cac:PaymentTerms/cbc:Note", namespaces=_NS)[0].text.startswith(terms.name))

    async def test_cii_carries_contact_electronic_address_and_payment_reference(self):
        """The CII states what the UBL does: seller contact (BG-6), both electronic addresses
        (BT-34/BT-49), the remittance reference (BT-83) and the BIC — one invoice, two
        syntaxes."""
        from fullfinity.enterprise.einvoice.models._cii import build_cii, _RAM

        doc = await self._build_invoice()
        await doc.fetch_related("company")
        await doc.company.update(iban="DE02120300000000202051", bic="BYLADEM1001",
                                 phone="+49 30 1234567", email="rechnung@example.de")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        root = etree.fromstring(await build_cii(doc))
        ns = {"ram": _RAM}

        def txt(xp):
            return root.xpath(xp, namespaces=ns)[0].text

        self.assertEqual(txt("//ram:SellerTradeParty/ram:URIUniversalCommunication/ram:URIID"), "DE123456789")
        self.assertEqual(root.xpath("//ram:BuyerTradeParty/ram:URIUniversalCommunication/ram:URIID/@schemeID",
                                    namespaces=ns), ["9930"])
        self.assertEqual(txt("//ram:SellerTradeParty/ram:DefinedTradeContact/ram:EmailURIUniversalCommunication/ram:URIID"),
                         "rechnung@example.de")
        self.assertEqual(txt("//ram:ApplicableHeaderTradeSettlement/ram:PaymentReference"), "RE-2026-0001")
        self.assertEqual(txt("//ram:PayeeSpecifiedCreditorFinancialInstitution/ram:BICID"), "BYLADEM1001")


    # -- Seller identity: VAT identifier vs tax registration number (BT-31 / BT-32) --------

    async def test_the_vat_identifier_carries_its_country_prefix(self):
        """BR-CO-9: a Tax ID entered without its prefix goes out as DE…, in both syntaxes."""
        from fullfinity.enterprise.einvoice.models._cii import build_cii, _RAM

        doc = await self._build_invoice()
        await doc.fetch_related("company")
        await doc.company.update(tax_number="123 456 789")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath(
            "//cac:AccountingSupplierParty//cac:PartyTaxScheme[cac:TaxScheme/cbc:ID='VAT']/cbc:CompanyID/text()",
            namespaces=_NS), ["DE123456789"])
        cii = etree.fromstring(await build_cii(doc))
        self.assertEqual(cii.xpath("//ram:SellerTradeParty/ram:SpecifiedTaxRegistration/ram:ID[@schemeID='VA']/text()",
                                   namespaces={"ram": _RAM}), ["DE123456789"])

    async def test_a_kleinunternehmer_is_stated_by_its_tax_number_with_the_exemption_note(self):
        """A German small business (§ 19 UStG) has a Steuernummer and no USt-IdNr.: the
        seller goes out under its tax registration number (BT-32, scheme FC) and never as a
        VAT identifier; the supply is exempt (E) with the § 19 wording as its exemption
        reason (BT-120) and as an invoice note (BT-22) — the note the printed invoice makes."""
        from fullfinity.enterprise.einvoice.models._cii import build_cii, _RAM

        note = "Gemäß § 19 UStG wird keine Umsatzsteuer berechnet."
        small = await self._category_tax("Kleinunternehmer (§ 19 UStG)", "Exempt", note)
        doc = await self._with_tax(await self._build_invoice(), small)
        await doc.fetch_related("company")
        await doc.company.update(tax_number=None, local_tax_number="21/815/08150", company_registry="HRB 4711")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertEqual(await validate_document(doc), [])

        root = etree.fromstring(await build_ubl(doc))
        schemes = root.xpath("//cac:AccountingSupplierParty//cac:PartyTaxScheme", namespaces=_NS)
        self.assertEqual(
            [(s.xpath("cac:TaxScheme/cbc:ID/text()", namespaces=_NS), s.xpath("cbc:CompanyID/text()", namespaces=_NS))
             for s in schemes],
            [(["FC"], ["21/815/08150"])],
        )
        self.assertEqual(root.xpath("//cac:TaxSubtotal/cac:TaxCategory/cbc:ID/text()", namespaces=_NS), ["E"])
        self.assertEqual(root.xpath("//cac:TaxSubtotal//cbc:TaxExemptionReason/text()", namespaces=_NS), [note])
        self.assertEqual(root.xpath("//cac:TaxSubtotal//cbc:TaxExemptionReasonCode", namespaces=_NS), [])
        self.assertEqual(root.xpath("/*/cbc:Note/text()", namespaces=_NS), [note])
        self.assertEqual(root.xpath("/*/cac:TaxTotal[1]/cbc:TaxAmount/text()", namespaces=_NS), ["0.00"])

        cii = etree.fromstring(await build_cii(doc))
        ns = {"ram": _RAM}
        self.assertEqual(
            [(e.get("schemeID"), e.text) for e in cii.xpath("//ram:SellerTradeParty/ram:SpecifiedTaxRegistration/ram:ID", namespaces=ns)],
            [("FC", "21/815/08150")],
        )
        self.assertEqual(cii.xpath("//ram:IncludedNote/ram:Content/text()", namespaces=ns), [note])

    async def test_a_seller_with_both_numbers_states_both(self):
        """A seller with a USt-IdNr. and a Steuernummer states each under its own scheme."""
        doc = await self._build_invoice()
        await doc.fetch_related("company")
        await doc.company.update(local_tax_number="21/815/08150")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        root = etree.fromstring(await build_ubl(doc))
        pairs = [
            (s.xpath("cac:TaxScheme/cbc:ID/text()", namespaces=_NS)[0], s.xpath("cbc:CompanyID/text()", namespaces=_NS)[0])
            for s in root.xpath("//cac:AccountingSupplierParty//cac:PartyTaxScheme", namespaces=_NS)
        ]
        self.assertEqual(pairs, [("VAT", "DE123456789"), ("FC", "21/815/08150")])

    async def test_the_seller_identity_each_category_needs(self):
        """BR-S-02/BR-E-02 accept the tax number alone; an intra-community supply needs the
        VAT identifier itself (BR-IC-02); with neither, the invoice is refused."""
        doc = await self._build_invoice()
        await doc.fetch_related("company")
        await doc.company.update(tax_number=None, local_tax_number=None, company_registry="HRB 4711")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertTrue(any("BR-S-02" in e for e in await validate_document(doc)))
        await doc.company.update(local_tax_number="21/815/08150")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertEqual(await validate_document(doc), [])
        ic = await self._category_tax("IC 0%", "Intra-Community Supply", "Steuerfreie ig. Lieferung")
        doc = await self._with_tax(doc, ic)
        self.assertTrue(any("BR-IC-02" in e for e in await validate_document(doc)))

    async def test_the_vatex_code_is_stated_beside_the_reason(self):
        """BT-121: a tax that names its VATEX code states it, before the wording in UBL and
        after the category in CII."""
        from fullfinity.enterprise.einvoice.models._cii import build_cii, _RAM

        ic = await self._category_tax("IC 0%", "Intra-Community Supply", "Steuerfreie ig. Lieferung")
        await ic.update(exemption_reason_code="VATEX-EU-IC")
        doc = await self._with_tax(await self._build_invoice(), ic)
        root = etree.fromstring(await build_ubl(doc))
        category = root.xpath("//cac:TaxSubtotal/cac:TaxCategory", namespaces=_NS)[0]
        self.assertEqual(
            [etree.QName(e).localname for e in category],
            ["ID", "Percent", "TaxExemptionReasonCode", "TaxExemptionReason", "TaxScheme"],
        )
        self.assertEqual(category.xpath("cbc:TaxExemptionReasonCode/text()", namespaces=_NS), ["VATEX-EU-IC"])
        cii = etree.fromstring(await build_cii(doc))
        self.assertEqual(cii.xpath("//ram:ApplicableHeaderTradeSettlement/ram:ApplicableTradeTax/ram:ExemptionReasonCode/text()",
                                   namespaces={"ram": _RAM}), ["VATEX-EU-IC"])

    # -- Document-level allowances and charges (BG-20 / BG-21) ------------------------------

    async def test_every_adjustment_has_a_reason_code(self):
        """Every invoice-wide adjustment a line can be maps to its UNCL 5189 / 7161 code —
        a new choice without one would raise only when an invoice using it is generated."""
        from fullfinity.enterprise.einvoice.models._ubl import ALLOWANCE_REASON_CODE, CHARGE_REASON_CODE
        from fullfinity.modules.invoicing.models._adjustments import INVOICE_ALLOWANCES, INVOICE_CHARGES

        self.assertEqual(sorted(ALLOWANCE_REASON_CODE), sorted(INVOICE_ALLOWANCES))
        self.assertEqual(sorted(CHARGE_REASON_CODE), sorted(INVOICE_CHARGES))
        self.assertEqual(
            get_model("FinancialDocumentLine")._fields["adjustment"].choices, INVOICE_ALLOWANCES + INVOICE_CHARGES
        )

    async def _mixed_invoice(self):
        """Items at 19% (200.00) and 7% (50.00), and 20.00 freight at 19%."""
        seven = await self._category_tax("VAT 7%", "Standard Rate", rate=7.0)
        doc = await self._build_invoice(with_tax=False, lines=[
            {"description": "Chair", "quantity": 2.0, "unit_price": 100.0},
            {"description": "Book", "quantity": 1.0, "unit_price": 50.0},
            {"description": "Freight", "quantity": 1.0, "unit_price": 20.0, "adjustment": "Freight"},
        ])
        nineteen = (await get_model("Tax").filter(name="VAT 19%").all())[-1]
        await doc.fetch_related("lines")
        for line in doc.lines:
            await line.update(taxes=[["set", [(seven if line.description == "Book" else nineteen).id]]])
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    async def _add_discount(self, doc, **vals):
        wizard = await get_model("InvoiceDiscountWizard").new({"document": doc.id, **vals})
        await wizard.action_apply()
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    async def test_a_percentage_discount_is_an_allowance_per_vat_rate(self):
        """Add Discount 10%: one allowance per VAT rate (20.00 at 19%, 5.00 at 7%) with its
        base and percentage; the freight is a charge. The items stay items, the totals and
        tax are the books' (BR-CO-13, BR-S-08), in both syntaxes."""
        from fullfinity.enterprise.einvoice.models._cii import build_cii, _RAM, _UDT

        doc = await self._add_discount(await self._mixed_invoice(), discount_type="Percentage", percentage=10.0)
        # 250 items - 25 discount + 20 freight = 245 net; tax 19% × 200 + 7% × 45 = 41.15.
        self.assertAlmostEqual(doc.total_amount, 286.15, places=2)
        self.assertEqual(await validate_document(doc), [])
        root = etree.fromstring(await build_ubl(doc))

        def txt(xpath):
            return root.xpath(xpath, namespaces=_NS)[0].text

        self.assertEqual(len(root.xpath("//cac:InvoiceLine", namespaces=_NS)), 2)
        allowances = sorted(
            (a.xpath("cac:TaxCategory/cbc:Percent/text()", namespaces=_NS)[0],
             a.xpath("cbc:Amount/text()", namespaces=_NS)[0],
             a.xpath("cbc:BaseAmount/text()", namespaces=_NS)[0],
             a.xpath("cbc:MultiplierFactorNumeric/text()", namespaces=_NS)[0],
             a.xpath("cbc:AllowanceChargeReasonCode/text()", namespaces=_NS)[0])
            for a in root.xpath("/*/cac:AllowanceCharge[cbc:ChargeIndicator='false']", namespaces=_NS)
        )
        self.assertEqual(allowances, [("19.00", "20.00", "200.00", "10", "95"), ("7.00", "5.00", "50.00", "10", "95")])
        charge = root.xpath("/*/cac:AllowanceCharge[cbc:ChargeIndicator='true']", namespaces=_NS)
        self.assertEqual(len(charge), 1)
        self.assertEqual(charge[0].xpath("cbc:AllowanceChargeReasonCode/text()", namespaces=_NS), ["FC"])
        self.assertEqual(charge[0].xpath("cbc:Amount/text()", namespaces=_NS), ["20.00"])
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:LineExtensionAmount"), "250.00")
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:AllowanceTotalAmount"), "25.00")
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:ChargeTotalAmount"), "20.00")
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:TaxExclusiveAmount"), "245.00")
        self.assertEqual(txt("//cac:LegalMonetaryTotal/cbc:PayableAmount"), "286.15")
        subtotals = {
            s.xpath("cac:TaxCategory/cbc:Percent/text()", namespaces=_NS)[0]:
            (s.xpath("cbc:TaxableAmount/text()", namespaces=_NS)[0], s.xpath("cbc:TaxAmount/text()", namespaces=_NS)[0])
            for s in root.xpath("//cac:TaxSubtotal", namespaces=_NS)
        }
        self.assertEqual(subtotals, {"19.00": ("200.00", "38.00"), "7.00": ("45.00", "3.15")})

        cii = etree.fromstring(await build_cii(doc))
        ns = {"ram": _RAM, "udt": _UDT}
        self.assertEqual(len(cii.xpath("//ram:IncludedSupplyChainTradeLineItem", namespaces=ns)), 2)
        self.assertEqual(
            sorted(cii.xpath("//ram:SpecifiedTradeAllowanceCharge[ram:ChargeIndicator/udt:Indicator='false']/ram:ActualAmount/text()",
                             namespaces=ns)),
            ["20.00", "5.00"],
        )
        summation = cii.xpath("//ram:SpecifiedTradeSettlementHeaderMonetarySummation", namespaces=ns)[0]
        self.assertEqual(
            [(etree.QName(e).localname, e.text) for e in summation][:4],
            [("LineTotalAmount", "250.00"), ("ChargeTotalAmount", "20.00"), ("AllowanceTotalAmount", "25.00"),
             ("TaxBasisTotalAmount", "245.00")],
        )

    async def test_a_fixed_discount_is_shared_by_amount_and_states_no_percentage(self):
        """A 30.00 discount over 220.00 at 19% and 50.00 at 7% is 24.44 + 5.56 — exactly 30 —
        and, given as an amount, carries no percentage."""
        doc = await self._mixed_invoice()
        await doc.fetch_related("lines")
        freight = next(line for line in doc.lines if line.description == "Freight")
        await freight.update(adjustment=None)  # an item here, so the 19% items are 220.00
        doc = await self._add_discount(doc, discount_type="Fixed", amount=30.0, reason="Special Rebate")
        await doc.fetch_related("lines")
        shares = sorted(round(-line.subtotal, 2) for line in doc.lines if line.adjustment == "Special Rebate")
        self.assertEqual(shares, [5.56, 24.44])
        root = etree.fromstring(await build_ubl(doc))
        self.assertEqual(root.xpath("//cbc:MultiplierFactorNumeric", namespaces=_NS), [])
        self.assertEqual(set(root.xpath("//cbc:AllowanceChargeReasonCode/text()", namespaces=_NS)), {"100"})

    async def test_a_discount_must_lower_the_invoice(self):
        """A "Discount" line with a positive amount would be stated to the customer as an
        allowance while it charges them more — refused where it is entered."""
        from fullfinity.engine.exceptions import ValidationError

        doc = await self._build_invoice()
        with self.assertRaises(ValidationError):
            await doc.update(lines=[["create", {"description": "Rabatt", "quantity": 1.0, "unit_price": 10.0,
                                                "adjustment": "Discount"}]])

    async def test_a_discount_needs_a_draft(self):
        doc = await self._build_invoice()
        await doc.update(state="Posted")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        with self.assertRaises(UserError):
            await doc.action_add_discount()


class TestSupportsTestModeOptIn(TestCase):
    """The Mode / Sandbox URL controls are declared on Integration and shown only where a
    category opts in. Asserted here, where this category's interface is installed."""

    async def test_this_category_opts_in(self):
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="Test Mode Probe (E-Invoicing)", integration_category="Accounting", provides=await get_model("Integration").provides_commands("e_invoicing")
        )
        integ = await Integration.filter(id=integ.id).first()
        self.assertTrue(integ.supports_test_mode)

    async def test_another_category_is_untouched(self):
        """The override narrows to its own records and delegates the rest, so installing a
        Access Point interface must not switch the control on for everything else."""
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="Other Category Probe (E-Invoicing)", integration_category="Communication"
        )
        integ = await Integration.filter(id=integ.id).first()
        self.assertFalse(integ.supports_test_mode)
