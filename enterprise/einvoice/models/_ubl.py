# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""EN 16931 / Peppol BIS Billing 3.0 UBL 2.1 builder.

Maps a FinancialDocument (customer invoice / credit note / debit note) to the standardised
UBL XML every Peppol Access Point accepts. The one non-trivial part is the tax breakdown:
EN 16931 requires a cac:TaxSubtotal per VAT category + rate, which we derive from the lines
(the document stores only a single rolled-up total_tax).

Prefixed helper module — not a model file.
"""

from decimal import Decimal, ROUND_HALF_UP

from lxml import etree

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.models._adjustments import INVOICE_ALLOWANCES, INVOICE_CHARGES

# UBL 2.1 namespaces.
_INV = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
_CN = "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"
_CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
_CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"

CUSTOMIZATION_ID = "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
PROFILE_ID = "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"

DOC_FORMAT = "Peppol BIS Billing 3.0"

# EN 16931 VAT category (UNCL5305) — the stored readable label maps to the standard code
# only here, at the wire boundary.
VAT_CATEGORY_CODE = {
    "Standard Rate": "S",
    "Zero Rated": "Z",
    "Exempt": "E",
    "Reverse Charge": "AE",
    "Intra-Community Supply": "K",
    "Export (Outside EU)": "G",
    "Outside Scope": "O",
}
# Categories whose VAT breakdown states WHY no VAT is charged (BT-120): BR-E-10, BR-AE-10,
# BR-IC-10, BR-G-10, BR-O-10. Zero rated is a rate, not an exemption — its breakdown must NOT
# carry a reason (BR-Z-10), nor may a standard-rated one (BR-S-10).
EXEMPTION_REASON_CATEGORIES = {"E", "AE", "K", "G", "O"}
# Categories whose invoice names the buyer's VAT identifier (BR-AE-02, BR-IC-02).
BUYER_VAT_CATEGORIES = {"AE", "K"}
# Categories for which only a VAT identifier names the seller — a tax registration number
# (BT-32) is not enough for an intra-community supply or an export (BR-IC-02, BR-G-02).
SELLER_VAT_ID_CATEGORIES = {"K", "G"}

# The scheme a seller's tax registration number (BT-32) is stated under — "FC", the fiscal
# number (a German Steuernummer), beside "VA" for the VAT identifier (BT-31).
TAX_REGISTRATION_SCHEME = "FC"

# An invoice-wide adjustment (`FinancialDocumentLine.adjustment`) as the standard codes it:
# an allowance's reason from UNCL 5189 (BT-98), a charge's from UNCL 7161 (BT-105). Every
# choice the line offers has one — pinned by test_every_adjustment_has_a_reason_code.
ALLOWANCE_REASON_CODE = {"Discount": "95", "Special Rebate": "100", "Turnover Bonus": "105"}
CHARGE_REASON_CODE = {"Freight": "FC", "Packing": "PC", "Rush Delivery": "AAT", "Other Charge": "ABK"}


def states_vat_ids(groups) -> bool:
    """Whether the parties' VAT identifiers go on the document. An invoice for a supply
    outside the scope of VAT (category O) must not carry them (BR-O-02 .. BR-O-04)."""
    return not any(code == "O" for code, _rate in groups)


def _q(value) -> Decimal:
    """Round to 2 decimals, half-up (the EN 16931 monetary rounding)."""
    return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _amount(parent, tag, ns, value, currency):
    el = etree.SubElement(parent, f"{{{ns}}}{tag}")
    el.text = f"{_q(value):.2f}"
    el.set("currencyID", currency)
    return el


def _unit_price_text(net: Decimal, quantity) -> str:
    """The net unit price as text — up to six decimals, never fewer than two. Item prices
    are not bound to two decimals (no BR-DEC rule covers BT-146), and rounding one to two
    would break quantity × price = line amount for a line like 3 × 3.333.

    Never negative (BR-27): the sign of a line lives in its quantity (`line_quantity`), so a
    discount line of -100.00 is 1 × 100.00 credited as -1 × 100.00."""
    qty = abs(Decimal(str(quantity or 0)))
    if not qty:
        return f"{abs(net):.2f}"
    unit = (abs(net) / qty).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP).normalize()
    return f"{unit:.2f}" if -unit.as_tuple().exponent <= 2 else f"{unit:f}"


def line_quantity(net: Decimal, quantity) -> str:
    """The invoiced quantity (BT-129) as text, carrying the line's sign: the price is never
    negative (BR-27), so a line whose net amount is negative — a discount line, a returned
    item — states a negative quantity, and quantity × price is still the line amount."""
    qty = abs(Decimal(str(quantity or 0)))
    if net < 0:
        qty = -qty
    return f"{qty:.4f}".rstrip("0").rstrip(".") or "0"


def country_code(country) -> str:
    """The ISO 3166-1 alpha-2 code an e-invoice names a country by (BR-CL-14). The Country
    record stores alpha-3 ("DEU"), which every validator refuses."""
    return country.iso_alpha_2() if country else ""


# UN/ECE Recommendation 20 — the unit code every syntax states a quantity in (BT-130).
# A line with no unit is counted in "one".
DEFAULT_UNIT_CODE = "C62"


def unit_code(line) -> str:
    """The line's UN/ECE Rec 20 unit (BT-130): its unit of measure's code."""
    return (line.uom.unece_code if line.uom else None) or DEFAULT_UNIT_CODE


def supply_date(document):
    """The actual delivery date (BT-72) when the document states no period: its supply date,
    or — what a blank supply date means on this document — the invoice date."""
    if document.supply_end_date:
        return None
    return document.supply_date or document.date


def deliver_to(document, buyer, groups):
    """The deliver-to party (BG-13) as `(name, street, city, zip, country code)`, or None.

    The delivery address when the document has one. An intra-community supply must name the
    country the goods went to (BR-IC-12); with no separate delivery address that is the
    buyer's."""
    address = document.delivery_address
    if address is None and any(code == "K" for code, _rate in groups):
        address = buyer
    if address is None:
        return None
    return (address.name, address.street, address.city, address.zip, country_code(address.country))


def payment_terms_text(document):
    """The payment terms (BT-20) as text: the terms the document was raised on, by name and
    with their description.

    A description carrying machine-readable cash-discount lines — the German
    `#SKONTO#TAGE=14#PROZENT=2.00#` syntax XRechnung reads (BR-DE-18) — keeps each such line
    on a line of its own, and the text ends with the line break that rule requires after
    the last one."""
    terms = document.payment_terms
    if not terms:
        return None
    description = (terms.description or "").strip()
    if any(line.strip().startswith("#") for line in description.splitlines()):
        return "\n".join(part for part in (terms.name, description) if part) + "\n"
    return " — ".join(part for part in (terms.name, description) if part)


async def tax_currency(document):
    """`(code, tax amount)` in the company's currency (BT-6 / BT-111) when the document is in
    another one, else None — the VAT the seller accounts for, as its books hold it
    (`tax_in_company_currency`: the booked tax once posted)."""
    await document.fetch_related("company", "company__currency", "currency")
    company_currency = document.company.currency if document.company else None
    if not company_currency or not document.currency or company_currency.id == document.currency.id:
        return None
    return company_currency.name, _q(await document.tax_in_company_currency())


def _text(parent, tag, ns, value):
    el = etree.SubElement(parent, f"{{{ns}}}{tag}")
    el.text = "" if value is None else str(value)
    return el


def tax_groups(document):
    """The document's VAT breakdown, its items and its invoice-wide adjustments, as every
    e-invoice syntax reports them.

    Returns `(groups, line_meta, adjustments)`:

    - `groups` maps `(category code, rate)` to `{"taxable", "tax", "reason", "reason_code",
      "items"}` — `taxable` is the items' net less the allowances plus the charges of that
      category (BR-S-08 and siblings), `items` the items' net alone;
    - `line_meta` lists `(line, label, code, rate, reason, net)` per item (BG-25);
    - `adjustments` lists one dict per invoice-wide discount or charge line (BG-20/BG-21):
      `{"line", "charge", "reason_code", "code", "rate", "amount"}`, the amount positive.

    A category's tax is the sum of the tax its lines charge and the books record
    (Tax.compute_line) — not the category's taxable × rate rounded again, which is a second
    answer and a cent off the invoice's own total on a many-line document. BR-CO-17 allows
    exactly this: its check tolerates line-level rounding (±1 unit of currency). Shared by
    the UBL and CII builders, so the two cannot disagree.
    """
    groups = {}
    line_meta = []
    adjustments = []
    for line in document.lines or []:
        if line.display_type in ("Section", "Note"):  # structural lines carry no amounts
            continue
        label, rate, reason, reason_code = _line_category(line)
        code = VAT_CATEGORY_CODE.get(label, "S")
        net = _q(line.subtotal)
        group = groups.setdefault(
            (code, float(rate)),
            {"taxable": Decimal("0.00"), "tax": Decimal("0.00"), "reason": reason, "reason_code": reason_code,
             "items": Decimal("0.00")},
        )
        group["taxable"] += net
        group["tax"] += _q(line.total - line.subtotal)
        if line.adjustment:
            charge = line.adjustment in INVOICE_CHARGES
            adjustments.append({
                "line": line,
                "charge": charge,
                "reason_code": (CHARGE_REASON_CODE if charge else ALLOWANCE_REASON_CODE)[line.adjustment],
                "code": code,
                "rate": rate,
                "amount": abs(net),
            })
            continue
        group["items"] += net
        line_meta.append((line, label, code, rate, reason, net))
    return groups, line_meta, adjustments


def adjustment_basis(adjustment, groups):
    """`(base, percent)` for an adjustment given as a percentage (BT-93/BT-94, BT-100/BT-101),
    or None. The base is its category's items; stated only when base × percent is the amount
    to the cent — otherwise (the items changed since, or two tax sets share the category) the
    amount stands alone, which is always valid."""
    percent = adjustment["line"].adjustment_percent
    if not percent:
        return None
    base = groups[(adjustment["code"], float(adjustment["rate"]))]["items"]
    if _q(base * Decimal(str(percent)) / 100) != adjustment["amount"]:
        return None
    return base, Decimal(str(percent))


def percent_text(value) -> str:
    """A percentage as the standard writes it: no trailing zeros ("5", "2.5", "10")."""
    return format(Decimal(str(value)).normalize(), "f")


def adjustment_totals(adjustments):
    """`(allowances, charges)` — the sums of the document-level allowances (BT-107) and
    charges (BT-108)."""
    allowances = sum((a["amount"] for a in adjustments if not a["charge"]), Decimal("0.00"))
    charges = sum((a["amount"] for a in adjustments if a["charge"]), Decimal("0.00"))
    return allowances, charges


async def document_notes(document) -> list:
    """The invoice notes (BT-22), in order: why a credit note was issued, then every legal
    mention the printed invoice makes — the wording of each exemption the lines use (the
    § 19 UStG small-business note among them; `FinancialDocument.tax_mentions`, the print's
    own list) and the issuing country's standing legal notice. Where the XML is the invoice
    (Germany, France), a mention the law requires must be in it, not only on the paper."""
    notes = []
    if document.type == "Credit Note" and document.credit_reason:
        notes.append(document.credit_reason)
    for mention in document.tax_mentions():
        if mention["reason"] and mention["reason"] not in notes:
            notes.append(mention["reason"])
    regime = await document.invoice_regime()
    if regime and (regime.legal_notice or "").strip():
        notes.append(regime.legal_notice.strip())
    return notes


def seller_identifiers(company, groups):
    """`(VAT identifier, tax registration number)` the seller is stated by (BT-31, BT-32).

    The company's Tax ID is its VAT identifier, stated with its country prefix (BR-CO-9);
    its Local Tax Number — the German Steuernummer — is its tax registration number. A
    supply outside the scope of VAT states no VAT identifier (BR-O-02), but may still carry
    the tax number; a seller with no VAT identifier at all (a German Kleinunternehmer) is
    stated by the tax number alone."""
    vat = company.country.vat_identifier(company.tax_number) if company.country else (company.tax_number or "")
    if not states_vat_ids(groups):
        vat = ""
    return vat or None, (company.local_tax_number or "").strip() or None


def buyer_vat_identifier(buyer, groups):
    """The buyer's VAT identifier (BT-48) with its country prefix, or None."""
    if not states_vat_ids(groups) or not buyer.tax_number:
        return None
    return buyer.country.vat_identifier(buyer.tax_number) if buyer.country else buyer.tax_number


async def preceding_invoice(document):
    """`(number, issue date)` of the invoice a credit note corrects, or None.

    The reversal records it as `source_document` (a number, unique per company); the date is
    read from that invoice when it is found."""
    if document.type != "Credit Note" or not document.source_document:
        return None
    source = await get_model("FinancialDocument").filter(
        number=document.source_document, company=document.company_id, type="Customer Invoice"
    ).first()
    return (document.source_document, source.date if source else None)


def document_totals(document):
    """`(tax-exclusive, tax, payable)` exactly as the e-invoice states them — the figures
    `validate_document` holds against the posted document. The tax-exclusive amount is the
    items less the allowances plus the charges (BR-CO-13): every line's net."""
    groups, _line_meta, _adjustments = tax_groups(document)
    net = _q(sum((g["taxable"] for g in groups.values()), Decimal("0.00")))
    tax = sum((_q(g["tax"]) for g in groups.values()), Decimal("0.00"))
    return net, tax, _q(net + tax)


def _line_category(line):
    """`(category label, rate, exemption reason, exemption reason code)` for a line — from
    its first VAT tax, or a zero default."""
    taxes = line.taxes or []
    for tax in taxes:
        return (
            tax.vat_category or "Standard Rate", tax.rate or 0.0, tax.exemption_reason or "",
            tax.exemption_reason_code or "",
        )
    # No tax on the line: treat as outside-scope 0% so the document still balances.
    return ("Outside Scope", 0.0, "", "")


def _party(parent, tag, *, name, endpoint_id, scheme, street, street2, city, zip_code,
           country_code, vat, legal_name, registry, tax_registration=None, contact_name=None,
           contact_phone=None, contact_email=None):
    party_wrap = etree.SubElement(parent, f"{{{_CAC}}}{tag}")
    party = etree.SubElement(party_wrap, f"{{{_CAC}}}Party")
    if endpoint_id and scheme:
        ep = _text(party, "EndpointID", _CBC, endpoint_id)
        ep.set("schemeID", scheme)
    pn = etree.SubElement(party, f"{{{_CAC}}}PartyName")
    _text(pn, "Name", _CBC, name)
    addr = etree.SubElement(party, f"{{{_CAC}}}PostalAddress")
    # Each line only when it has a value: an empty element is refused outright
    # (PEPPOL-EN16931-R008), and a missing city or post code then fails the rule that names
    # it (XRechnung BR-DE-3/4/8/9) rather than an anonymous "empty element".
    if street:
        _text(addr, "StreetName", _CBC, street)
    if street2:
        _text(addr, "AdditionalStreetName", _CBC, street2)
    if city:
        _text(addr, "CityName", _CBC, city)
    if zip_code:
        _text(addr, "PostalZone", _CBC, zip_code)
    country = etree.SubElement(addr, f"{{{_CAC}}}Country")
    _text(country, "IdentificationCode", _CBC, (country_code or "").upper())
    # The VAT identifier (BT-31/BT-48) under the VAT scheme; a tax registration number
    # (BT-32) under any other — the fiscal number's.
    for number, scheme in ((vat, "VAT"), (tax_registration, TAX_REGISTRATION_SCHEME)):
        if number:
            pts = etree.SubElement(party, f"{{{_CAC}}}PartyTaxScheme")
            _text(pts, "CompanyID", _CBC, number)
            ts = etree.SubElement(pts, f"{{{_CAC}}}TaxScheme")
            _text(ts, "ID", _CBC, scheme)
    ple = etree.SubElement(party, f"{{{_CAC}}}PartyLegalEntity")
    _text(ple, "RegistrationName", _CBC, legal_name or name)
    if registry:
        _text(ple, "CompanyID", _CBC, registry)
    # Seller contact (cac:Contact) — valid Peppol, and required by some national profiles
    # (e.g. XRechnung BR-DE-2..4). Emitted whenever we have any of the details.
    if contact_name or contact_phone or contact_email:
        contact = etree.SubElement(party, f"{{{_CAC}}}Contact")
        if contact_name:
            _text(contact, "Name", _CBC, contact_name)
        if contact_phone:
            _text(contact, "Telephone", _CBC, contact_phone)
        if contact_email:
            _text(contact, "ElectronicMail", _CBC, contact_email)
    return party


_FETCH = (
    "company", "company__country", "company__currency", "contact", "contact__country",
    "invoice_address", "invoice_address__country", "delivery_address", "delivery_address__country",
    "currency", "payment_terms",
    "lines", "lines__taxes", "lines__product", "lines__product__product", "lines__uom",
)


async def build_ubl(document) -> bytes:
    """Serialise a posted customer invoice / credit note to Peppol BIS Billing 3.0 UBL bytes."""
    await document.fetch_related(*_FETCH)
    company = document.company
    buyer = document.invoice_address or document.contact
    currency = document.currency.name if document.currency else "EUR"

    is_credit = document.type == "Credit Note"
    root_ns = _CN if is_credit else _INV
    root_tag = "CreditNote" if is_credit else "Invoice"
    nsmap = {None: root_ns, "cbc": _CBC, "cac": _CAC}
    root = etree.Element(f"{{{root_ns}}}{root_tag}", nsmap=nsmap)

    # The CustomizationID is profile-driven — the base is Peppol BIS Billing 3.0; national
    # profile modules (e.g. XRechnung) override _einvoice_customization_id via __inherit__.
    _text(root, "CustomizationID", _CBC, await document._einvoice_customization_id())
    _text(root, "ProfileID", _CBC, PROFILE_ID)
    _text(root, "ID", _CBC, document.number or str(document.id))
    _text(root, "IssueDate", _CBC, document.date.isoformat() if document.date else "")
    if document.due_date and not is_credit:
        _text(root, "DueDate", _CBC, document.due_date.isoformat())
    if is_credit:
        _text(root, "CreditNoteTypeCode", _CBC, "381")
    else:
        _text(root, "InvoiceTypeCode", _CBC, "380")
    # The invoice notes (BT-22): why a credit note was issued and the legal mentions the
    # printed invoice makes. One cbc:Note holding them all — Peppol BIS allows one note on a
    # document (PEPPOL-EN16931-R002), and this builder is the Peppol one too.
    notes = await document_notes(document)
    if notes:
        _text(root, "Note", _CBC, "\n".join(notes))
    _text(root, "DocumentCurrencyCode", _CBC, currency)
    accounting = await tax_currency(document)
    if accounting:
        _text(root, "TaxCurrencyCode", _CBC, accounting[0])
    if document.reference:
        _text(root, "BuyerReference", _CBC, document.reference)
    # A service supplied over a period states it (BG-14, cac:InvoicePeriod) — the document's
    # own supply period, the same one the printed invoice states.
    if document.supply_end_date:
        period = etree.SubElement(root, f"{{{_CAC}}}InvoicePeriod")
        _text(period, "StartDate", _CBC, (document.supply_date or document.date).isoformat())
        _text(period, "EndDate", _CBC, document.supply_end_date.isoformat())
    # A credit note names the invoice it corrects (BT-25/BT-26, cac:BillingReference).
    # Without it the recipient — and a clearance authority — has a negative document that
    # reverses nothing in particular.
    preceding = await preceding_invoice(document)
    if preceding:
        br = etree.SubElement(root, f"{{{_CAC}}}BillingReference")
        ref = etree.SubElement(br, f"{{{_CAC}}}InvoiceDocumentReference")
        _text(ref, "ID", _CBC, preceding[0])
        if preceding[1]:
            _text(ref, "IssueDate", _CBC, preceding[1].isoformat())

    groups, line_meta, adjustments = tax_groups(document)
    seller_vat, seller_tax_registration = seller_identifiers(company, groups)

    # Parties -------------------------------------------------------------------------
    _party(
        root, "AccountingSupplierParty",
        name=company.name, endpoint_id=company.peppol_endpoint_id, scheme=company.peppol_scheme,
        street=company.street, street2=company.street2, city=company.city, zip_code=company.zip,
        country_code=country_code(company.country),
        vat=seller_vat, tax_registration=seller_tax_registration,
        legal_name=company.name, registry=company.company_registry,
        contact_name=company.name, contact_phone=company.phone, contact_email=company.email,
    )
    _party(
        root, "AccountingCustomerParty",
        name=buyer.name, endpoint_id=buyer.peppol_endpoint_id, scheme=buyer.peppol_scheme,
        street=buyer.street, street2=buyer.street2, city=buyer.city, zip_code=buyer.zip,
        country_code=country_code(buyer.country),
        vat=buyer_vat_identifier(buyer, groups), legal_name=buyer.name, registry=None,
    )

    # Delivery (BG-13): the supply date (BT-72) and where the goods went. UBL places it after
    # the parties and before the payment means.
    delivered = supply_date(document)
    ship_to = deliver_to(document, buyer, groups)
    if delivered or ship_to:
        delivery = etree.SubElement(root, f"{{{_CAC}}}Delivery")
        if delivered:
            _text(delivery, "ActualDeliveryDate", _CBC, delivered.isoformat())
        if ship_to:
            name, street, city, zip_code, ship_country = ship_to
            location = etree.SubElement(delivery, f"{{{_CAC}}}DeliveryLocation")
            addr = etree.SubElement(location, f"{{{_CAC}}}Address")
            if street:
                _text(addr, "StreetName", _CBC, street)
            if city:
                _text(addr, "CityName", _CBC, city)
            if zip_code:
                _text(addr, "PostalZone", _CBC, zip_code)
            country = etree.SubElement(addr, f"{{{_CAC}}}Country")
            _text(country, "IdentificationCode", _CBC, ship_country)
            party = etree.SubElement(delivery, f"{{{_CAC}}}DeliveryParty")
            _text(etree.SubElement(party, f"{{{_CAC}}}PartyName"), "Name", _CBC, name)

    # Payment means: SEPA credit transfer to the seller's IBAN (BT-84). Emitted when set.
    if company.iban:
        pm = etree.SubElement(root, f"{{{_CAC}}}PaymentMeans")
        _text(pm, "PaymentMeansCode", _CBC, "58")  # UNCL4461 58 = SEPA credit transfer
        # The remittance reference the payer quotes (BT-83): this document's own number,
        # which is what an incoming payment is matched on — not the buyer's reference.
        if document.number:
            _text(pm, "PaymentID", _CBC, document.number)
        fa = etree.SubElement(pm, f"{{{_CAC}}}PayeeFinancialAccount")
        _text(fa, "ID", _CBC, company.iban.replace(" ", ""))
        _text(fa, "Name", _CBC, company.name)
        if company.bic:
            fi = etree.SubElement(fa, f"{{{_CAC}}}FinancialInstitutionBranch")
            _text(fi, "ID", _CBC, company.bic)
    terms_text = payment_terms_text(document)
    if terms_text:
        _text(etree.SubElement(root, f"{{{_CAC}}}PaymentTerms"), "Note", _CBC, terms_text)

    # Document-level allowances and charges (BG-20/BG-21): each invoice-wide adjustment
    # line, under its own VAT category, after the payment terms as UBL orders it.
    for adjustment in adjustments:
        ac = etree.SubElement(root, f"{{{_CAC}}}AllowanceCharge")
        _text(ac, "ChargeIndicator", _CBC, "true" if adjustment["charge"] else "false")
        _text(ac, "AllowanceChargeReasonCode", _CBC, adjustment["reason_code"])
        _text(ac, "AllowanceChargeReason", _CBC, item_name(adjustment["line"]))
        basis = adjustment_basis(adjustment, groups)
        if basis:
            _text(ac, "MultiplierFactorNumeric", _CBC, percent_text(basis[1]))
        _amount(ac, "Amount", _CBC, adjustment["amount"], currency)
        if basis:
            _amount(ac, "BaseAmount", _CBC, basis[0], currency)
        cat = etree.SubElement(ac, f"{{{_CAC}}}TaxCategory")
        _text(cat, "ID", _CBC, adjustment["code"])
        if adjustment["code"] != "O":  # not subject to VAT: no rate (BR-O-06, BR-O-07)
            _text(cat, "Percent", _CBC, f"{Decimal(str(adjustment['rate'])):.2f}")
        _text(etree.SubElement(cat, f"{{{_CAC}}}TaxScheme"), "ID", _CBC, "VAT")

    # Tax breakdown: group lines by (category, rate) -----------------------------------
    tax_total_amount = Decimal("0.00")
    tax_total = etree.SubElement(root, f"{{{_CAC}}}TaxTotal")
    subtotals = []
    for (code, rate), g in groups.items():
        tax_amt = _q(g["tax"])
        tax_total_amount += tax_amt
        subtotals.append((code, rate, g["taxable"], tax_amt, g["reason"], g["reason_code"]))
    _amount(tax_total, "TaxAmount", _CBC, tax_total_amount, currency)
    for code, rate, taxable, tax_amt, reason, reason_code in subtotals:
        st = etree.SubElement(tax_total, f"{{{_CAC}}}TaxSubtotal")
        _amount(st, "TaxableAmount", _CBC, taxable, currency)
        _amount(st, "TaxAmount", _CBC, tax_amt, currency)
        cat = etree.SubElement(st, f"{{{_CAC}}}TaxCategory")
        _text(cat, "ID", _CBC, code)
        # The breakdown always states its rate (BT-119) — 0.00 for a category outside the
        # scope of VAT; XRechnung requires it (BR-DE-14) and EN 16931 allows it.
        _text(cat, "Percent", _CBC, f"{Decimal(str(rate)):.2f}")
        if code in EXEMPTION_REASON_CATEGORIES:
            # The coded reason (BT-121, VATEX) where the tax names one, then its wording.
            if reason_code:
                _text(cat, "TaxExemptionReasonCode", _CBC, reason_code)
            if reason:
                _text(cat, "TaxExemptionReason", _CBC, reason)
        ts = etree.SubElement(cat, f"{{{_CAC}}}TaxScheme")
        _text(ts, "ID", _CBC, "VAT")
    # The VAT in the seller's accounting currency (BT-111), when that is not the document's:
    # a second TaxTotal carrying the amount alone (BR-53).
    if accounting:
        _amount(etree.SubElement(root, f"{{{_CAC}}}TaxTotal"), "TaxAmount", _CBC, accounting[1], accounting[0])

    # Monetary totals ------------------------------------------------------------------
    # Items (BT-106), less the allowances (BT-107), plus the charges (BT-108) — BR-CO-13.
    line_ext = sum((m[5] for m in line_meta), Decimal("0.00"))
    allowances, charges = adjustment_totals(adjustments)
    tax_excl = _q(line_ext - allowances + charges)
    tax_incl = _q(tax_excl + tax_total_amount)
    lmt = etree.SubElement(root, f"{{{_CAC}}}LegalMonetaryTotal")
    _amount(lmt, "LineExtensionAmount", _CBC, line_ext, currency)
    _amount(lmt, "TaxExclusiveAmount", _CBC, tax_excl, currency)
    _amount(lmt, "TaxInclusiveAmount", _CBC, tax_incl, currency)
    if any(not a["charge"] for a in adjustments):
        _amount(lmt, "AllowanceTotalAmount", _CBC, allowances, currency)
    if any(a["charge"] for a in adjustments):
        _amount(lmt, "ChargeTotalAmount", _CBC, charges, currency)
    _amount(lmt, "PayableAmount", _CBC, tax_incl, currency)

    # Lines ----------------------------------------------------------------------------
    line_tag = "CreditNoteLine" if is_credit else "InvoiceLine"
    qty_tag = "CreditedQuantity" if is_credit else "InvoicedQuantity"
    for idx, (line, label, code, rate, reason, net) in enumerate(line_meta, start=1):
        ln = etree.SubElement(root, f"{{{_CAC}}}{line_tag}")
        _text(ln, "ID", _CBC, str(idx))
        qty = _text(ln, qty_tag, _CBC, line_quantity(net, line.quantity))
        qty.set("unitCode", unit_code(line))
        _amount(ln, "LineExtensionAmount", _CBC, net, currency)
        item = etree.SubElement(ln, f"{{{_CAC}}}Item")
        _text(item, "Name", _CBC, item_name(line))
        # The product's HS code (BT-158, scheme UNTDID 7143 "HS"), before the tax category
        # as UBL orders it. A national profile may rename the scheme (India: HSN).
        template = line.product.product if line.product else None
        if template and template.hs_code:
            cc = etree.SubElement(item, f"{{{_CAC}}}CommodityClassification")
            icc = _text(cc, "ItemClassificationCode", _CBC, template.hs_code)
            icc.set("listID", "HS")
        ctc = etree.SubElement(item, f"{{{_CAC}}}ClassifiedTaxCategory")
        _text(ctc, "ID", _CBC, code)
        if code != "O":  # a line not subject to VAT has no rate (BR-O-05)
            _text(ctc, "Percent", _CBC, f"{Decimal(str(rate)):.2f}")
        cts = etree.SubElement(ctc, f"{{{_CAC}}}TaxScheme")
        _text(cts, "ID", _CBC, "VAT")
        # The item NET price (BT-146): the line's net per unit, so quantity × price is the
        # line amount (PEPPOL-EN16931-R120). The entered unit price is wrong here twice
        # over — it holds the tax when the tax is inclusive, and it is before the line's
        # discount, which this document carries no allowance for.
        price = etree.SubElement(ln, f"{{{_CAC}}}Price")
        price_el = etree.SubElement(price, f"{{{_CBC}}}PriceAmount")
        price_el.text = _unit_price_text(net, line.quantity)
        price_el.set("currencyID", currency)

    # National-profile hook: let a country module inject/adjust UBL elements (e.g. XRechnung's
    # buyer reference) into the built document.
    await document._einvoice_augment_ubl(root)
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)


def item_name(line) -> str:
    """The item name (BT-153): the line's description, else its product's name."""
    return (line.description or (line.product.name if line.product else "") or "Item")[:255]
