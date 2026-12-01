# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What a check and a Positive Pay file say, as text. Pure helpers — no models, no clock.

A check's legal amount is written in English words in the US and Canada whatever language
the rest of the software speaks, so the words are deliberately not translated.
"""
import csv
import io
from decimal import ROUND_HALF_UP, Decimal

_ONES = ["Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
         "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen",
         "Nineteen"]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
_SCALES = [(10**12, "Trillion"), (10**9, "Billion"), (10**6, "Million"), (1000, "Thousand")]


def _below_thousand(n: int) -> str:
    parts = []
    if n >= 100:
        parts.append(f"{_ONES[n // 100]} Hundred")
        n %= 100
    if n >= 20:
        parts.append(_TENS[n // 10] + (f"-{_ONES[n % 10]}" if n % 10 else ""))
    elif n or not parts:
        parts.append(_ONES[n])
    return " ".join(parts)


def number_in_words(n: int) -> str:
    """12345 → "Twelve Thousand Three Hundred Forty-Five"."""
    if n == 0:
        return "Zero"
    parts = []
    for value, name in _SCALES:
        if n >= value:
            parts.append(f"{_below_thousand(n // value)} {name}")
            n %= value
    if n:
        parts.append(_below_thousand(n))
    return " ".join(parts)


def _cents(amount) -> int:
    return int((Decimal(str(amount or 0)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def amount_in_words(amount) -> str:
    """1234.5 → "One Thousand Two Hundred Thirty-Four and 50/100" — the legal amount line."""
    cents = _cents(amount)
    return f"{number_in_words(cents // 100)} and {cents % 100:02d}/100"


def amount_in_figures(amount) -> str:
    """1234.5 → "**1,234.50" — leading asterisks so nothing can be written in front of it."""
    cents = _cents(amount)
    return f"**{cents // 100:,}.{cents % 100:02d}"


# ── Positive Pay ────────────────────────────────────────────────────────────────────────

_DATE_FORMATS = {
    "MM/DD/YYYY": "%m/%d/%Y",
    "YYYY-MM-DD": "%Y-%m-%d",
    "MMDDYYYY": "%m%d%Y",
    "YYMMDD": "%y%m%d",
}
POSITIVE_PAY_DATE_FORMATS = list(_DATE_FORMATS)
POSITIVE_PAY_AMOUNT_FORMATS = ["Decimal (1234.56)", "Cents (123456)"]


def build_positive_pay(rows, *, date_format="MM/DD/YYYY", amount_format="Decimal (1234.56)",
                       header=True, include_payee=True, issue_code="I", void_code="V") -> str:
    """The Positive Pay issue file: one CSV line per issued or voided check.

    `rows` are dicts with `account`, `number`, `date`, `amount`, `payee`, `voided`. Columns
    are Account Number, Check Number, Issue Date, Amount, [Payee,] Record Type — the order
    bank portals map by default; a bank that wants another order maps the columns once in
    its own upload screen.
    """
    fmt = _DATE_FORMATS[date_format]
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    columns = ["Account Number", "Check Number", "Issue Date", "Amount"]
    if include_payee:
        columns.append("Payee")
    columns.append("Record Type")
    if header:
        writer.writerow(columns)
    for row in rows:
        cents = _cents(row["amount"])
        amount = str(cents) if amount_format.startswith("Cents") else f"{cents // 100}.{cents % 100:02d}"
        line = [row["account"], row["number"], row["date"].strftime(fmt), amount]
        if include_payee:
            line.append(row["payee"] or "")
        line.append(void_code if row["voided"] else issue_code)
        writer.writerow(line)
    return out.getvalue()
