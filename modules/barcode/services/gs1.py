# SPDX-License-Identifier: Apache-2.0
"""GS1 element-string *mechanics* — pure functions, no ORM, no interpretation.

This module does only what the GS1 standard fixes and nobody customises: split a
raw scanned string into ``(AI, value)`` segments using the standard Application-
Identifier lengths (FNC1-terminated for variable-length AIs) and apply the implied
decimal scaling for the measure families. It deliberately does **not** decide what an
AI *means* (Product / Lot / Serial / …) — that mapping is customer-configurable and
lives in ``BarcodeRuleSet`` (driven by ``BarcodeRule`` rows, overridable via
``__inherit__``).

Split this way: GS1 *mechanics* are stable here; GS1 *interpretation* is extensible
on the model.
"""

# FNC1 group separator emitted by scanners between variable-length AIs.
FNC1 = "\x1d"

# Fixed-length AIs: AI -> content length (defined by the GS1 General Specifications).
_AI_FIXED = {
    "00": 18,  # SSCC
    "01": 14,  # GTIN
    "02": 14,  # GTIN of contained trade items
    "11": 6,  # production date (YYMMDD)
    "13": 6,  # packaging date
    "15": 6,  # best-before date
    "17": 6,  # expiration date
    "20": 2,  # internal product variant
}

# Variable-length AIs: terminated by FNC1 or end of string.
_AI_VARIABLE = {"10", "21", "30", "37"}

# Measure families (4-digit AI, fixed 6-digit content, 4th digit = implied decimals):
# 31xx weight/length/area/volume (metric), 32xx (imperial), 33xx-36xx logistic measures.
_MEASURE_PREFIXES = {"31", "32", "33", "34", "35", "36"}


# AIs whose value carries a trailing GS1 mod-10 check digit (GTIN-8/12/13/14, SSCC-18).
_CHECK_DIGIT_AIS = {"00", "01", "02"}


def mod10_check_digit(digits):
    """Return the GS1 standard mod-10 check digit for a numeric string (excl. the check digit).

    Weights alternate 3,1 from the rightmost data digit. Works for GTIN-8/12/13/14 and
    SSCC-18 (the length only determines how many digits are weighted).
    """
    total = 0
    for i, ch in enumerate(reversed(digits)):
        total += int(ch) * (3 if i % 2 == 0 else 1)
    return (10 - (total % 10)) % 10


def is_check_digit_valid(code):
    """True if `code` is all-digits and its last digit is a valid GS1 mod-10 check digit."""
    if not code or not code.isdigit() or len(code) < 2:
        return False
    return mod10_check_digit(code[:-1]) == int(code[-1])


def strip_symbology(raw):
    """Drop a leading symbology identifier (e.g. ]C1, ]d2, ]Q3) if the scanner sent one."""
    if raw.startswith("]") and len(raw) >= 3:
        return raw[3:]
    return raw


def looks_gs1(raw):
    """Heuristic: does this scan look like a GS1 element string?

    True when an FNC1 separator is present, a GS1 symbology identifier was sent, or
    the string opens with an SSCC/GTIN AI of plausible length. Plain product/EAN
    barcodes fall through to non-GS1 resolution.
    """
    if not raw:
        return False
    if FNC1 in raw:
        return True
    if raw.startswith("]"):
        return True
    body = strip_symbology(raw)
    return body[:2] in ("01", "00") and len(body) >= 16


def _read_ai(s, i):
    """Return (ai, content_length_or_None, decimals_or_None) at position i, or (None, None, None)."""
    two = s[i : i + 2]
    if two in _MEASURE_PREFIXES and len(s) >= i + 4 and s[i + 2 : i + 4].isdigit():
        return s[i : i + 4], 6, int(s[i + 3])
    if two in _AI_FIXED:
        return two, _AI_FIXED[two], None
    if two in _AI_VARIABLE:
        return two, None, None
    return None, None, None


def tokenize_gs1(raw):
    """Split a GS1 element string into raw ``{ai, value, raw_value}`` segments.

    Measure-family values are returned as floats with the standard decimal scaling
    applied; every other value is the raw string. AIs are **not** typed here. Parsing
    stops at the first unrecognised AI (the remainder is left rather than guessed).
    """
    s = strip_symbology(raw or "")
    out = []
    i, n = 0, len(s)
    while i < n:
        if s[i] == FNC1:
            i += 1
            continue
        ai, length, decimals = _read_ai(s, i)
        if not ai:
            break
        i += len(ai)
        if length is None:
            end = s.find(FNC1, i)
            if end == -1:
                end = n
            raw_value = s[i:end]
            i = end
        else:
            raw_value = s[i : i + length]
            i += length
        if not raw_value:
            continue
        value = raw_value
        if decimals is not None and raw_value.isdigit():
            value = int(raw_value) / (10**decimals) if decimals else float(int(raw_value))
        segment = {"ai": ai, "value": value, "raw_value": raw_value}
        # GTIN/SSCC carry a mod-10 check digit; flag misreads so the resolver can reject them.
        if ai in _CHECK_DIGIT_AIS:
            segment["check_digit_valid"] = is_check_digit_valid(raw_value)
        out.append(segment)
    return out
