# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The Portuguese QR payload — Ordinance 195/2020, Technical Specifications v1.1.

A pure function of a dict, deliberately: the composition rules are fiddly and exact, and the
authority publishes worked examples, so this is the one part of the module that can be tested
against the source rather than against our own expectations. `test_pt_qr.py` asserts it
reproduces the ordinance's own simplified-invoice example byte for byte.

The rules it implements, all from paragraph 3 of the specification:

  - each field is ``Code`` + ``:`` + value, no spaces
  - fields are joined with ``*``, ALWAYS in the order of the paragraph-4 table
  - monetary values are euros, ``.`` decimal, always two places, no thousands separator,
    and a document in another currency is converted BEFORE it gets here
  - a field marked ``+`` is mandatory; one marked ``++`` is written only when there is
    information for it, and omitted entirely otherwise
  - up to three tax country regions (I/J/K groups)
  - no value may exceed the maximum length in the table
  - field ``S`` is free-form, ``;``-separated, and may never contain ``*``

Symbol parameters (paragraph 2) live with the caller that rasterizes it: ECC ``M``, byte mode,
2 points per module, version >= 9, minimum 30x30 mm, 0.25 cm margin.
"""

# (code, mandatory) in the exact order of the table in paragraph 4. Order is not cosmetic —
# the specification says "always in the order indicated", and a scanner validating against AT
# reads positionally.
FIELD_ORDER = (
    ("A", True), ("B", True), ("C", True), ("D", True), ("E", True), ("F", True),
    ("G", True), ("H", True),
    ("I1", True), ("I2", False), ("I3", False), ("I4", False), ("I5", False),
    ("I6", False), ("I7", False), ("I8", False),
    ("J1", False), ("J2", False), ("J3", False), ("J4", False), ("J5", False),
    ("J6", False), ("J7", False), ("J8", False),
    ("K1", False), ("K2", False), ("K3", False), ("K4", False), ("K5", False),
    ("K6", False), ("K7", False), ("K8", False),
    ("L", False), ("M", False),
    ("N", True), ("O", True),
    ("P", False),
    ("Q", True), ("R", True),
    ("S", False),
)

# Maximum size per the paragraph-4 table. Exceeding one is a malformed code, not a long one.
MAX_LENGTH = {
    "A": 9, "B": 30, "C": 12, "D": 2, "E": 1, "F": 8, "G": 60, "H": 70,
    "I1": 5, "J1": 5, "K1": 5, "Q": 4, "R": 4, "S": 65,
}
_MONETARY_MAX = 16

# What a document issued to someone who did not give a tax number carries. Not a placeholder
# we invented — the specification names this exact value for "Consumidor final".
FINAL_CONSUMER_TIN = "999999990"


def money(value):
    """A monetary field: euros, dot decimal, always two places, no thousands separator."""
    return f"{float(value or 0):.2f}"


def compose(fields):
    """The QR message for `fields` — ``{code: value}`` using the codes above.

    Omits an optional field with no value, which the specification requires ("in the absence
    of information, the respective field should not be created") — writing ``I2:`` or
    ``I2:0.00`` for a rate the document does not use is a different document.

    Raises `ValueError` for a missing mandatory field or an over-length value, rather than
    emitting a code that scans and fails validation at AT. A wrong QR that scans is worse
    than one that was refused at the till.
    """
    parts = []
    for code, mandatory in FIELD_ORDER:
        raw = fields.get(code)
        value = "" if raw is None else str(raw).strip()
        if not value:
            if mandatory:
                raise ValueError(f"Portuguese QR: mandatory field {code} is missing")
            continue
        limit = MAX_LENGTH.get(code, _MONETARY_MAX)
        if len(value) > limit:
            raise ValueError(f"Portuguese QR: field {code} exceeds its {limit}-character limit")
        if code == "S" and "*" in value:
            # `*` is the field separator; inside a value it would split the message.
            raise ValueError("Portuguese QR: field S may not contain '*'")
        parts.append(f"{code}:{value}")
    return "*".join(parts)


def tax_region_fields(regions):
    """The I/J/K groups from up to three tax country regions.

    `regions` is a list of dicts, each ``{"region": "PT", "exempt_base", "reduced_base",
    "reduced_tax", "intermediate_base", "intermediate_tax", "standard_base", "standard_tax"}``
    with any subset of the amounts. The first becomes I, the second J, the third K — the
    specification allows "up to a maximum of three country region simultaneously".

    A region carrying no VAT rate at all takes ``I1:0``, which is what the specification says
    for a document issued without an indication of the rate.
    """
    if not regions:
        return {}
    if len(regions) > 3:
        raise ValueError("Portuguese QR: at most three tax country regions may be declared")
    out = {}
    for prefix, region in zip(("I", "J", "K"), regions):
        out[f"{prefix}1"] = region.get("region") or "0"
        for suffix, key in (
            ("2", "exempt_base"), ("3", "reduced_base"), ("4", "reduced_tax"),
            ("5", "intermediate_base"), ("6", "intermediate_tax"),
            ("7", "standard_base"), ("8", "standard_tax"),
        ):
            amount = region.get(key)
            # Only when there IS information for it — a rate the document did not use is
            # omitted, not zeroed.
            if amount is not None:
                out[f"{prefix}{suffix}"] = money(amount)
    return out


def hash_characters(signature_b64):
    """Field Q — "4 characters from Hash", per Article 6(3)(a) of Ordinance 363/2010.

    The characters at positions 1, 11, 21 and 31 of the base64 signature (1-indexed).

    NOT verified against the ordinance itself: this module's primary source is the QR
    specification, which names 363/2010 without restating it. Isolated here, and in
    `_sign`, so that confirming it against the ordinance touches two functions and no
    callers. **Verify before go-live** — a wrong Q produces a code that scans and fails
    validation at AT, which is the worst of both outcomes.
    """
    if not signature_b64:
        return ""
    positions = (0, 10, 20, 30)
    if len(signature_b64) <= positions[-1]:
        raise ValueError("Portuguese QR: signature is too short to take the hash characters from")
    return "".join(signature_b64[p] for p in positions)
