# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""How banks spell an account: IBAN and domestic routing/account number normalisation and
checks. A plain helper module (kept out of model discovery by its leading underscore), shared
by the bank account model and every bank-file format."""


def normalize_iban(raw: str) -> str:
    """Strip spaces and upper-case — the canonical electronic IBAN form."""
    return "".join((raw or "").split()).upper()


def iban_is_valid(raw: str) -> bool:
    """ISO 13616 IBAN check: length + the mod-97 checksum (must equal 1).

    Move the first four chars to the end, map letters A–Z to 10–35, and check the
    resulting number mod 97 == 1.
    """
    iban = normalize_iban(raw)
    if len(iban) < 15 or len(iban) > 34:
        return False
    if not iban[:2].isalpha() or not iban[2:4].isdigit():
        return False
    if not iban.isalnum():
        return False
    rearranged = iban[4:] + iban[:4]
    numeric = "".join(str(ord(c) - 55) if c.isalpha() else c for c in rearranged)
    try:
        return int(numeric) % 97 == 1
    except ValueError:
        return False


def normalize_domestic(raw: str) -> str:
    """An account or routing number as banks key it: no spaces, dashes or dots."""
    return "".join(ch for ch in (raw or "") if ch not in " -.\t").upper()


def aba_routing_is_valid(raw: str) -> bool:
    """A US ABA routing transit number: nine digits whose 3-7-1 weighted sum is a
    multiple of ten (the check digit is the ninth)."""
    rtn = normalize_domestic(raw)
    if len(rtn) != 9 or not rtn.isdigit():
        return False
    weights = (3, 7, 1) * 3
    return sum(int(d) * w for d, w in zip(rtn, weights)) % 10 == 0


# What a routing code must look like, per bank country (its ISO 3166 alpha-3 code, as Country.code stores it). A country absent here
# has no format check yet — its code is stored as given and the bank file that uses it
# validates what that format needs.
ROUTING_VALIDATORS = {
    "USA": (aba_routing_is_valid, "a US routing number is nine digits with a valid check digit"),
}

# US account numbers are at most 17 characters — the width of the account field in every
# US bank file (NACHA's DFI Account Number, check MICR lines).
ACCOUNT_NUMBER_LIMITS = {"USA": 17}
