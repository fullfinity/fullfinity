# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""EN 16931 CII builder — UN/CEFACT Cross Industry Invoice (D16B), the XML syntax of
XRechnung-CII and the data embedded in a Factur-X / ZUGFeRD hybrid PDF.

The second syntax EN 16931 binds to, beside the UBL builder. Every figure, code and party
comes from the helpers the UBL builder uses (`tax_groups`, `deliver_to`, `country_code`, …),
so the two syntaxes cannot state different invoices — only the element names differ. The
guideline (BT-24) is the profile's: `_einvoice_customization_id()`, the same hook UBL reads.

Prefixed helper module — not a model file.
"""

from decimal import Decimal

from lxml import etree

from ._ubl import (
    _FETCH, _q, _unit_price_text, EXEMPTION_REASON_CATEGORIES, TAX_REGISTRATION_SCHEME, adjustment_basis,
    adjustment_totals, buyer_vat_identifier, country_code, deliver_to, document_notes, item_name, line_quantity,
    payment_terms_text, percent_text, preceding_invoice, seller_identifiers, supply_date, tax_currency, tax_groups,
    unit_code,
)

_RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
_RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
_UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"
_QDT = "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"

# Peppol BIS billing process (BT-23) — the same business process the UBL carries.
BUSINESS_PROCESS_ID = "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"
# The specification identifier (BT-24) of the EN 16931 profile of Factur-X 1.0 / ZUGFeRD 2.x —
# one specification published under two names.
FACTURX_EN16931_GUIDELINE_ID = "urn:cen.eu:en16931:2017"


def _t(parent, ns, tag, value, **attrs):
    el = etree.SubElement(parent, f"{{{ns}}}{tag}")
    el.text = "" if value is None else str(value)
    for k, v in attrs.items():
        el.set(k, str(v))
    return el


def _money(parent, tag, value, currency=None):
    if currency:
        return _t(parent, _RAM, tag, f"{_q(value):.2f}", currencyID=currency)
    return _t(parent, _RAM, tag, f"{_q(value):.2f}")


def _date(parent, tag, value, ns=_UDT):
    wrap = etree.SubElement(parent, f"{{{_RAM}}}{tag}")
    _t(wrap, ns, "DateTimeString", value.strftime("%Y%m%d"), format="102")
    return wrap


def _trade_party(parent, tag, *, name, street, street2, city, zip_code, country, vat,
                 tax_registration=None, registry=None, endpoint_id=None, scheme=None, contact_name=None,
                 contact_phone=None, contact_email=None):
    """A TradeParty in the D16B element order: Name, legal organisation, contact, address,
    electronic address, tax registration."""
    party = etree.SubElement(parent, f"{{{_RAM}}}{tag}")
    _t(party, _RAM, "Name", name)
    if registry:  # legal registration identifier (BT-30)
        _t(etree.SubElement(party, f"{{{_RAM}}}SpecifiedLegalOrganization"), _RAM, "ID", registry)
    if contact_name or contact_phone or contact_email:
        contact = etree.SubElement(party, f"{{{_RAM}}}DefinedTradeContact")
        if contact_name:
            _t(contact, _RAM, "PersonName", contact_name)
        if contact_phone:
            _t(etree.SubElement(contact, f"{{{_RAM}}}TelephoneUniversalCommunication"), _RAM, "CompleteNumber", contact_phone)
        if contact_email:
            _t(etree.SubElement(contact, f"{{{_RAM}}}EmailURIUniversalCommunication"), _RAM, "URIID", contact_email)
    addr = etree.SubElement(party, f"{{{_RAM}}}PostalTradeAddress")
    if zip_code:
        _t(addr, _RAM, "PostcodeCode", zip_code)
    if street:
        _t(addr, _RAM, "LineOne", street)
    if street2:
        _t(addr, _RAM, "LineTwo", street2)
    if city:
        _t(addr, _RAM, "CityName", city)
    _t(addr, _RAM, "CountryID", country)
    if endpoint_id and scheme:
        uri = etree.SubElement(party, f"{{{_RAM}}}URIUniversalCommunication")
        _t(uri, _RAM, "URIID", endpoint_id, schemeID=scheme)
    # The VAT identifier (BT-31/BT-48, scheme VA), then a tax registration number (BT-32,
    # scheme FC — the fiscal number).
    for number, number_scheme in ((vat, "VA"), (tax_registration, TAX_REGISTRATION_SCHEME)):
        if number:
            reg = etree.SubElement(party, f"{{{_RAM}}}SpecifiedTaxRegistration")
            _t(reg, _RAM, "ID", number, schemeID=number_scheme)
    return party


async def build_cii(document) -> bytes:
    """Serialise a posted customer invoice / credit note to EN 16931 CII bytes, carrying the
    guideline of the document's profile."""
    await document.fetch_related(*_FETCH)
    company = document.company
    buyer = document.invoice_address or document.contact
    currency = document.currency.name if document.currency else "EUR"
    is_credit = document.type == "Credit Note"

    nsmap = {"rsm": _RSM, "ram": _RAM, "udt": _UDT, "qdt": _QDT}
    root = etree.Element(f"{{{_RSM}}}CrossIndustryInvoice", nsmap=nsmap)

    # Context: business process (BT-23) and specification identifier (BT-24).
    ctx = etree.SubElement(root, f"{{{_RSM}}}ExchangedDocumentContext")
    bp = etree.SubElement(ctx, f"{{{_RAM}}}BusinessProcessSpecifiedDocumentContextParameter")
    _t(bp, _RAM, "ID", BUSINESS_PROCESS_ID)
    gl = etree.SubElement(ctx, f"{{{_RAM}}}GuidelineSpecifiedDocumentContextParameter")
    _t(gl, _RAM, "ID", await document._einvoice_customization_id())

    # Header document
    doc = etree.SubElement(root, f"{{{_RSM}}}ExchangedDocument")
    _t(doc, _RAM, "ID", document.number or str(document.id))
    _t(doc, _RAM, "TypeCode", "381" if is_credit else "380")
    if document.date:
        _date(doc, "IssueDateTime", document.date)
    # The invoice notes (BT-22) — the UBL builder's, one IncludedNote each.
    for note in await document_notes(document):
        _t(etree.SubElement(doc, f"{{{_RAM}}}IncludedNote"), _RAM, "Content", note)

    txn = etree.SubElement(root, f"{{{_RSM}}}SupplyChainTradeTransaction")

    # Lines + tax grouping — the UBL builder's, so the two syntaxes report one breakdown.
    groups, line_meta, adjustments = tax_groups(document)
    seller_vat, seller_tax_registration = seller_identifiers(company, groups)

    for idx, (line, _label, code, rate, _reason, net) in enumerate(line_meta, start=1):
        item = etree.SubElement(txn, f"{{{_RAM}}}IncludedSupplyChainTradeLineItem")
        ld = etree.SubElement(item, f"{{{_RAM}}}AssociatedDocumentLineDocument")
        _t(ld, _RAM, "LineID", str(idx))
        prod = etree.SubElement(item, f"{{{_RAM}}}SpecifiedTradeProduct")
        _t(prod, _RAM, "Name", item_name(line))
        template = line.product.product if line.product else None
        if template and template.hs_code:
            cls = etree.SubElement(prod, f"{{{_RAM}}}DesignatedProductClassification")
            _t(cls, _RAM, "ClassCode", template.hs_code, listID="HS")
        agr = etree.SubElement(item, f"{{{_RAM}}}SpecifiedLineTradeAgreement")
        # The item NET price (BT-146) — the line's net per unit, never negative (BR-27); the
        # entered unit price holds an inclusive tax and is before the line's discount.
        price = etree.SubElement(agr, f"{{{_RAM}}}NetPriceProductTradePrice")
        _t(price, _RAM, "ChargeAmount", _unit_price_text(net, line.quantity))
        deliv = etree.SubElement(item, f"{{{_RAM}}}SpecifiedLineTradeDelivery")
        _t(deliv, _RAM, "BilledQuantity", line_quantity(net, line.quantity), unitCode=unit_code(line))
        settle = etree.SubElement(item, f"{{{_RAM}}}SpecifiedLineTradeSettlement")
        tax = etree.SubElement(settle, f"{{{_RAM}}}ApplicableTradeTax")
        _t(tax, _RAM, "TypeCode", "VAT")
        _t(tax, _RAM, "CategoryCode", code)
        if code != "O":  # a line not subject to VAT has no rate (BR-O-05)
            _t(tax, _RAM, "RateApplicablePercent", f"{Decimal(str(rate)):.2f}")
        summ = etree.SubElement(settle, f"{{{_RAM}}}SpecifiedTradeSettlementLineMonetarySummation")
        _money(summ, "LineTotalAmount", net)

    # Header agreement (parties)
    agr = etree.SubElement(txn, f"{{{_RAM}}}ApplicableHeaderTradeAgreement")
    if document.reference:
        _t(agr, _RAM, "BuyerReference", document.reference)
    _trade_party(
        agr, "SellerTradeParty", name=company.name, street=company.street, street2=company.street2,
        city=company.city, zip_code=company.zip, country=country_code(company.country),
        vat=seller_vat, tax_registration=seller_tax_registration, registry=company.company_registry,
        endpoint_id=company.peppol_endpoint_id, scheme=company.peppol_scheme,
        contact_name=company.name, contact_phone=company.phone, contact_email=company.email,
    )
    _trade_party(
        agr, "BuyerTradeParty", name=buyer.name, street=buyer.street, street2=buyer.street2,
        city=buyer.city, zip_code=buyer.zip, country=country_code(buyer.country),
        vat=buyer_vat_identifier(buyer, groups),
        endpoint_id=buyer.peppol_endpoint_id, scheme=buyer.peppol_scheme,
    )

    # Header delivery: where the goods went (BG-13) and when (BT-72).
    delivery = etree.SubElement(txn, f"{{{_RAM}}}ApplicableHeaderTradeDelivery")
    ship_to = deliver_to(document, buyer, groups)
    if ship_to:
        name, street, city, zip_code, ship_country = ship_to
        party = etree.SubElement(delivery, f"{{{_RAM}}}ShipToTradeParty")
        _t(party, _RAM, "Name", name)
        addr = etree.SubElement(party, f"{{{_RAM}}}PostalTradeAddress")
        if zip_code:
            _t(addr, _RAM, "PostcodeCode", zip_code)
        if street:
            _t(addr, _RAM, "LineOne", street)
        if city:
            _t(addr, _RAM, "CityName", city)
        _t(addr, _RAM, "CountryID", ship_country)
    delivered = supply_date(document)
    if delivered:
        event = etree.SubElement(delivery, f"{{{_RAM}}}ActualDeliverySupplyChainEvent")
        _date(event, "OccurrenceDateTime", delivered)

    # Header settlement (references, currency, payment means, tax breakdown, terms, totals)
    settle = etree.SubElement(txn, f"{{{_RAM}}}ApplicableHeaderTradeSettlement")
    # The remittance reference the payer quotes (BT-83): this document's own number.
    if company.iban and document.number:
        _t(settle, _RAM, "PaymentReference", document.number)
    accounting = await tax_currency(document)
    if accounting:
        _t(settle, _RAM, "TaxCurrencyCode", accounting[0])
    _t(settle, _RAM, "InvoiceCurrencyCode", currency)
    if company.iban:
        pm = etree.SubElement(settle, f"{{{_RAM}}}SpecifiedTradeSettlementPaymentMeans")
        _t(pm, _RAM, "TypeCode", "58")  # SEPA credit transfer
        fa = etree.SubElement(pm, f"{{{_RAM}}}PayeePartyCreditorFinancialAccount")
        _t(fa, _RAM, "IBANID", company.iban.replace(" ", ""))
        _t(fa, _RAM, "AccountName", company.name)
        if company.bic:
            fi = etree.SubElement(pm, f"{{{_RAM}}}PayeeSpecifiedCreditorFinancialInstitution")
            _t(fi, _RAM, "BICID", company.bic)

    tax_total = Decimal("0.00")
    for (code, rate), g in groups.items():
        tax_amt = _q(g["tax"])
        tax_total += tax_amt
        tax = etree.SubElement(settle, f"{{{_RAM}}}ApplicableTradeTax")
        _money(tax, "CalculatedAmount", tax_amt)
        _t(tax, _RAM, "TypeCode", "VAT")
        if code in EXEMPTION_REASON_CATEGORIES and g["reason"]:
            _t(tax, _RAM, "ExemptionReason", g["reason"])
        _money(tax, "BasisAmount", g["taxable"])
        _t(tax, _RAM, "CategoryCode", code)
        # The coded reason (BT-121, VATEX), where the tax names one.
        if code in EXEMPTION_REASON_CATEGORIES and g["reason_code"]:
            _t(tax, _RAM, "ExemptionReasonCode", g["reason_code"])
        # Always stated, 0.00 outside the scope of VAT (BR-DE-14; EN 16931 allows it).
        _t(tax, _RAM, "RateApplicablePercent", f"{Decimal(str(rate)):.2f}")

    # A service supplied over a period (BG-14).
    if document.supply_end_date:
        period = etree.SubElement(settle, f"{{{_RAM}}}BillingSpecifiedPeriod")
        _date(period, "StartDateTime", document.supply_date or document.date)
        _date(period, "EndDateTime", document.supply_end_date)

    # Document-level allowances and charges (BG-20/BG-21) — the UBL builder's, each under
    # its own VAT category.
    for adjustment in adjustments:
        ac = etree.SubElement(settle, f"{{{_RAM}}}SpecifiedTradeAllowanceCharge")
        indicator = etree.SubElement(ac, f"{{{_RAM}}}ChargeIndicator")
        _t(indicator, _UDT, "Indicator", "true" if adjustment["charge"] else "false")
        basis = adjustment_basis(adjustment, groups)
        if basis:
            _t(ac, _RAM, "CalculationPercent", percent_text(basis[1]))
            _money(ac, "BasisAmount", basis[0])
        _money(ac, "ActualAmount", adjustment["amount"])
        _t(ac, _RAM, "ReasonCode", adjustment["reason_code"])
        _t(ac, _RAM, "Reason", item_name(adjustment["line"]))
        cat = etree.SubElement(ac, f"{{{_RAM}}}CategoryTradeTax")
        _t(cat, _RAM, "TypeCode", "VAT")
        _t(cat, _RAM, "CategoryCode", adjustment["code"])
        if adjustment["code"] != "O":  # not subject to VAT: no rate (BR-O-06, BR-O-07)
            _t(cat, _RAM, "RateApplicablePercent", f"{Decimal(str(adjustment['rate'])):.2f}")

    terms_text = payment_terms_text(document)
    due = document.due_date if not is_credit else None
    if terms_text or due:
        terms = etree.SubElement(settle, f"{{{_RAM}}}SpecifiedTradePaymentTerms")
        if terms_text:
            _t(terms, _RAM, "Description", terms_text)
        if due:
            _date(terms, "DueDateDateTime", due)

    # Items (BT-106), less the allowances (BT-107), plus the charges (BT-108) — BR-CO-13.
    line_ext = sum((m[5] for m in line_meta), Decimal("0.00"))
    allowances, charges = adjustment_totals(adjustments)
    basis_total = _q(line_ext - allowances + charges)
    grand = _q(basis_total + tax_total)
    mon = etree.SubElement(settle, f"{{{_RAM}}}SpecifiedTradeSettlementHeaderMonetarySummation")
    _money(mon, "LineTotalAmount", line_ext)
    if any(a["charge"] for a in adjustments):
        _money(mon, "ChargeTotalAmount", charges)
    if any(not a["charge"] for a in adjustments):
        _money(mon, "AllowanceTotalAmount", allowances)
    _money(mon, "TaxBasisTotalAmount", basis_total)
    _money(mon, "TaxTotalAmount", tax_total, currency)
    # The VAT in the seller's accounting currency (BT-111), when that is not the document's.
    if accounting:
        _money(mon, "TaxTotalAmount", accounting[1], accounting[0])
    _money(mon, "GrandTotalAmount", grand)
    _money(mon, "DuePayableAmount", grand)

    # The invoice a credit note corrects (BT-25/BT-26) — the UBL builder's answer.
    preceding = await preceding_invoice(document)
    if preceding:
        ref = etree.SubElement(settle, f"{{{_RAM}}}InvoiceReferencedDocument")
        _t(ref, _RAM, "IssuerAssignedID", preceding[0])
        if preceding[1]:
            _date(ref, "FormattedIssueDateTime", preceding[1], ns=_QDT)

    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)
