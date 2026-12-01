# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""EN 16931 / Peppol document-precondition validation.

Checks the source invoice carries everything a compliant Peppol BIS document needs, before
we generate/transmit — so the user gets an actionable "fix the VAT number on the company"
rather than an opaque Access Point rejection. This is the high-value subset of the EN 16931
business rules (identity, both parties, addressing, tax breakdown consistency); the full
~200-rule Schematron is run by the Access Point provider (validate_einvoice) at send time.

Prefixed helper module — not a model file.
"""

from fullfinity.engine.base import t

from ._ubl import (
    BUYER_VAT_CATEGORIES, EXEMPTION_REASON_CATEGORIES, SELLER_VAT_ID_CATEGORIES, VAT_CATEGORY_CODE,
    document_totals,
)


async def validate_document(document) -> list:
    """Return a list of human-readable rule violations ([] means it's ready to generate)."""
    await document.fetch_related(
        "company", "company__country", "contact", "contact__country",
        "invoice_address", "invoice_address__country", "currency", "lines", "lines__taxes",
        "lines__uom",
    )
    company = document.company
    buyer = document.invoice_address or document.contact
    errors = []

    # Document identity
    if not document.number:
        errors.append(t("Invoice has no number (BR-02)."))
    if not document.date:
        errors.append(t("Invoice has no issue date (BR-03)."))
    if not document.currency:
        errors.append(t("Invoice has no currency (BR-05)."))

    # Seller (Corner 1)
    if not (company and company.name):
        errors.append(t("Seller name is missing (BR-06)."))
    if not (company and company.country and company.country.code):
        errors.append(t("Seller country code is missing (BR-08)."))
    if not (company and company.peppol_endpoint_id and company.peppol_scheme):
        errors.append(t("Seller Peppol endpoint ID / scheme is missing — required to send on the network."))

    # Buyer (Corner 4)
    if not (buyer and buyer.name):
        errors.append(t("Buyer name is missing (BR-07)."))
    if not (buyer and buyer.country and buyer.country.code):
        errors.append(t("Buyer country code is missing (BR-10)."))
    if not (buyer and buyer.peppol_endpoint_id and buyer.peppol_scheme):
        errors.append(t("Buyer Peppol endpoint ID / scheme is missing — required to route on the network."))

    # Lines + tax breakdown
    product_lines = [l for l in (document.lines or []) if l.display_type not in ("Section", "Note")]
    if not product_lines:
        errors.append(t("Invoice has no invoice lines (BR-16)."))
    codes = set()
    for line in product_lines:
        label = line.description or f"#{line.id}"
        if not line.taxes:
            errors.append(t("Line '{label}' has no tax category (BR-CO-4).", label=label))
        elif len(line.taxes) > 1:
            # An e-invoice line carries exactly ONE VAT category and rate (BT-151/BT-152).
            # The line's tax is the sum of all its taxes, so stating the first one's rate
            # beside it would report, say, 19% over an amount that is 4%.
            errors.append(
                t(
                    "Line '{label}' carries more than one tax; an e-invoice line has exactly one "
                    "VAT category and rate (BT-151).",
                    label=label,
                )
            )
        # The quantity's unit (BT-130) is a standard code; a unit without one would go out
        # as "one" and state a different quantity than was sold.
        if line.uom and not line.uom.unece_code:
            errors.append(
                t(
                    "Line '{label}' is in the unit '{unit}', which has no UN/ECE unit code. "
                    "Set it on the unit (BT-130).",
                    label=label,
                    unit=line.uom.name,
                )
            )
        for tax in list(line.taxes or [])[:1]:
            code = VAT_CATEGORY_CODE.get(tax.vat_category or "Standard Rate", "S")
            codes.add(code)
            if code in EXEMPTION_REASON_CATEGORIES and not tax.exemption_reason:
                errors.append(
                    t(
                        "Tax '{tax}' is category '{category}' but has no exemption reason "
                        "(BR-E-10/BR-AE-10/BR-IC-10/BR-G-10/BR-O-10).",
                        tax=tax.name,
                        category=tax.vat_category,
                    )
                )
        if not line.taxes:
            codes.add("O")  # the builder states an untaxed line as outside the scope of VAT

    # A supply outside the scope of VAT is invoiced on its own: such an invoice states no VAT
    # identifiers, so it cannot also carry taxed lines (BR-O-11 .. BR-O-14).
    if "O" in codes and len(codes) > 1:
        errors.append(
            t(
                "A supply outside the scope of VAT must be invoiced on its own document, apart "
                "from lines with any other VAT category (BR-O-11)."
            )
        )
    # Every category but "outside scope" names the seller: by its VAT identifier, or — for
    # standard, zero-rated, exempt and reverse-charge supplies — by its tax registration
    # number alone (BR-S-02, BR-Z-02, BR-E-02, BR-AE-02), as a German Kleinunternehmer
    # without a VAT ID is. An intra-community supply or an export needs the VAT identifier
    # itself (BR-IC-02, BR-G-02).
    has_vat_id = bool(company and (company.tax_number or "").strip())
    has_tax_number = bool(company and (company.local_tax_number or "").strip())
    if codes & SELLER_VAT_ID_CATEGORIES and not has_vat_id:
        errors.append(
            t("An intra-community supply or an export must state the company's VAT number — "
              "set its Tax ID (BR-IC-02, BR-G-02).")
        )
    elif codes - {"O"} and not (has_vat_id or has_tax_number):
        errors.append(
            t("This invoice must state the company's VAT number or tax number — set its Tax ID "
              "or its Local Tax Number (BR-S-02, BR-E-02).")
        )
    # The buyer must be able to identify the seller: by its VAT identifier, else its legal
    # registration (BR-CO-26). An invoice outside the scope of VAT states no VAT identifier.
    states_vat_id = has_vat_id and "O" not in codes
    if not states_vat_id and not (company and (company.company_registry or "").strip()):
        errors.append(
            t("Without a VAT number on the invoice, the company's Company Registry must be "
              "stated so the buyer can identify the seller (BR-CO-26).")
        )
    # Reverse charge and intra-community supply name the buyer's too (BR-AE-02, BR-IC-02).
    if codes & BUYER_VAT_CATEGORIES and not (buyer and buyer.tax_number):
        errors.append(
            t("Buyer VAT number is required for a reverse-charge or intra-community supply (BR-AE-02, BR-IC-02).")
        )

    # The e-invoice must state the document's own figures. It is built from the lines at the
    # standard's two decimals; the books hold them at the currency's rounding. Where those
    # differ (a currency with more decimals than the standard allows), the transmitted
    # invoice would carry a total the ledger never booked — refused rather than sent.
    if product_lines and document.currency:
        _net, tax, payable = document_totals(document)
        if abs(float(tax) - document.total_tax) > 1e-6 or abs(float(payable) - document.total_amount) > 1e-6:
            errors.append(
                t(
                    "The e-invoice totals ({payable}, tax {tax}) differ from the posted document "
                    "({total}, tax {total_tax}).",
                    payable=f"{payable:.2f}",
                    tax=f"{tax:.2f}",
                    total=f"{document.total_amount:.2f}",
                    total_tax=f"{document.total_tax:.2f}",
                )
            )

    return errors
