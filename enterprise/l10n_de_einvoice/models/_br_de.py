# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The XRechnung national business rules (BR-DE) that depend on data the user keeps.

Source: the KoSIT XRechnung Schematron (github.com/itplr-kosit/xrechnung-schematron),
release v2.6.0 for XRechnung 3.0.2 — `common.sch` (the regular expressions below, verbatim)
and the UBL / CII rule files. Each rule is either GUARANTEED by the generator (`_ubl.py`,
`_cii.py` in einvoice: the code always writes what the rule asks) or CHECKED here before
generation, with a message naming the field the user must fill. The rules that concern
structures the generator never writes (card payment, direct debit, attachments, sub-lines,
the extension and CVD profiles) cannot be violated by it.

  Rule        What it asks                                    How it is met
  BR-DE-1     payment instructions (BG-16)                    checked: company IBAN
  BR-DE-2     seller contact group (BG-6)                     generator: always written
  BR-DE-3/4   seller city / post code                         checked
  BR-DE-5     seller contact point (BT-41)                    generator: the company name
  BR-DE-6/7   seller telephone / email                        checked
  BR-DE-8/9   buyer city / post code                          checked
  BR-DE-10/11 deliver-to city / post code                     checked (when a delivery address)
  BR-DE-14    VAT category rate in every breakdown            generator: always, 0.00 for O
  BR-DE-15    buyer reference (Leitweg-ID)                    checked: the document Reference
  BR-DE-16    seller VAT ID or tax number for taxed supplies  checked by the EN 16931 rules
  BR-DE-17    invoice type code from the allowed list         generator: 380 / 381
  BR-DE-18    cash-discount (Skonto) lines in BT-20           checked; generator ends the text
                                                              with the line break the rule needs
  BR-DE-19    a valid IBAN for SEPA credit transfer           checked (ISO 13616 check digits)
  BR-DE-21    the XRechnung specification identifier          generator
  BR-DE-23    credit transfer carries the account only        generator: code 58 + IBAN
  BR-DE-27    telephone with at least three digits            checked
  BR-DE-28    a well-formed email address                     checked
  BR-DE-TMP-32 a delivery date or period                      generator: supply date, else
                                                              the invoice date, or the period
  BR-TMP-6/7  date formats                                    generator
  not applicable (never written): BR-DE-20, 22, 24, 25, 26, 30, 31, BR-TMP-2..5, BR-DEX-*, CVD.
"""
import re

from fullfinity.engine.base import *
from fullfinity.engine.fields import field_label

from fullfinity.enterprise.einvoice.models._ubl import payment_terms_text

# Verbatim from KoSIT `common.sch` (XPath regular expressions; these have the same meaning in
# Python's `re`, with `^`/`$` anchoring the whole value).
SKONTO_REGEX = re.compile(r"(^|\r?\n)#(SKONTO)#TAGE=([0-9]+#PROZENT=[0-9]+\.[0-9]{2})(#BASISBETRAG=-?[0-9]+\.[0-9]{2})?#$")
EMAIL_REGEX = re.compile(r"^[^@\s]+@([^@.\s]+\.)+[^@.\s]+$")
TELEPHONE_REGEX = re.compile(r".*([0-9].*){3,}.*")
IBAN_REGEX = re.compile(r"^[A-Z]{2}[0-9]{2}[a-zA-Z0-9]{0,30}$")


def iban_is_valid(raw) -> bool:
    """KoSIT's `xr:checkIBAN`: whitespace removed, the IBAN pattern, then the ISO 13616
    check digits (the first four characters moved to the end, letters as 10..35, mod 97 = 1)."""
    iban = re.sub(r"\s", "", raw or "")
    if not IBAN_REGEX.match(iban):
        return False
    rearranged = iban[4:] + iban[:4]
    digits = "".join(str(int(ch, 36)) for ch in rearranged.upper())
    return int(digits) % 97 == 1


def skonto_lines_valid(terms_text) -> bool:
    """BR-DE-18 on the payment terms text: every line that starts with `#` is a cash-discount
    line in the exact syntax. Free text without such lines is not constrained."""
    lines = [line.strip() for line in re.split(r"\r?\n", terms_text or "")]
    return all(SKONTO_REGEX.search(line) for line in lines if line.startswith("#"))


def _blank(value) -> bool:
    return not (value or "").strip()


async def xrechnung_errors(document) -> list:
    """The BR-DE rules this document's data would break, as messages naming what to fill."""
    await document.fetch_related(
        "company", "contact", "invoice_address", "delivery_address", "payment_terms",
    )
    Company = get_model("Company")
    Contact = get_model("Contact")
    company = document.company
    buyer = document.invoice_address or document.contact
    errors = []

    # BT-10: the Leitweg-ID (or another buyer reference) travels as the document Reference.
    if _blank(document.reference):
        errors.append(t(
            "XRechnung requires a Buyer Reference (Leitweg-ID) — set it in the invoice's {field} (BR-DE-15).",
            field=field_label(get_model("FinancialDocument"), "reference"),
        ))

    # The seller's address and contact point (BG-5, BG-6).
    if company:
        for value, field_name, rule in ((company.city, "city", "BR-DE-3"), (company.zip, "zip", "BR-DE-4")):
            if _blank(value):
                errors.append(t(
                    "XRechnung requires the seller's {field} — set it on the company {company} ({rule}).",
                    field=field_label(Company, field_name), company=company.name, rule=rule,
                ))
        if _blank(company.phone):
            errors.append(t(
                "XRechnung requires a seller telephone number — set the {field} of the company {company} (BR-DE-6).",
                field=field_label(Company, "phone"), company=company.name,
            ))
        elif not TELEPHONE_REGEX.match(company.phone):
            errors.append(t(
                "The {field} of the company {company} must contain at least three digits (BR-DE-27).",
                field=field_label(Company, "phone"), company=company.name,
            ))
        if _blank(company.email):
            errors.append(t(
                "XRechnung requires a seller email address — set the {field} of the company {company} (BR-DE-7).",
                field=field_label(Company, "email"), company=company.name,
            ))
        elif not EMAIL_REGEX.match(company.email.strip()):
            errors.append(t(
                "The {field} of the company {company} is not a valid email address (BR-DE-28).",
                field=field_label(Company, "email"), company=company.name,
            ))

        # Payment instructions: a SEPA credit transfer to the company's account (BG-16, BG-17).
        if _blank(company.iban):
            errors.append(t(
                "XRechnung requires payment instructions — set the {field} of the company {company} (BR-DE-1).",
                field=field_label(Company, "iban"), company=company.name,
            ))
        elif not iban_is_valid(company.iban):
            errors.append(t(
                "The {field} of the company {company} is not a valid IBAN — check it for a typo (BR-DE-19).",
                field=field_label(Company, "iban"), company=company.name,
            ))

    # The buyer's address (BG-8).
    if buyer:
        for value, field_name, rule in ((buyer.city, "city", "BR-DE-8"), (buyer.zip, "zip", "BR-DE-9")):
            if _blank(value):
                errors.append(t(
                    "XRechnung requires the buyer's {field} — set it on {contact} ({rule}).",
                    field=field_label(Contact, field_name), contact=buyer.name, rule=rule,
                ))

    # The deliver-to address (BG-15), written whenever the document has a delivery address
    # (`deliver_to`); one that is the buyer's own address was checked just above.
    delivery = document.delivery_address
    if delivery is not None and delivery.id != (buyer.id if buyer else None):
        for value, field_name, rule in ((delivery.city, "city", "BR-DE-10"), (delivery.zip, "zip", "BR-DE-11")):
            if _blank(value):
                errors.append(t(
                    "XRechnung requires the delivery address's {field} — set it on {contact} ({rule}).",
                    field=field_label(Contact, field_name), contact=delivery.name, rule=rule,
                ))

    # Cash discount (Skonto) in the payment terms (BT-20).
    if document.payment_terms and not skonto_lines_valid(payment_terms_text(document)):
        errors.append(t(
            "The payment terms {terms} have a line starting with # that is not a cash discount line. "
            "Write it in the terms' {field} exactly as #SKONTO#TAGE=14#PROZENT=2.00# — capital letters, "
            "the percentage with two decimals — or remove the # (BR-DE-18).",
            terms=document.payment_terms.name,
            field=field_label(get_model("PaymentTerm"), "description"),
        ))
    return errors
