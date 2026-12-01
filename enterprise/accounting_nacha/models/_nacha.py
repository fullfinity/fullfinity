# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""NACHA (ACH) file builder — the fixed-width format every US bank accepts for ACH origination.

Pure: no models, no clock. The caller hands in the originator's settings and the entries,
and gets back the file text. Prefixed helper module — not a model file.

Layout (Nacha Operating Rules, Appendix Three). Every record is 94 characters:

    1  File Header
    5  Batch Header        ┐ one batch per Standard Entry Class (CCD to businesses,
    6  Entry Detail        │ PPD to individuals)
    7  Addenda (optional)  │ remittance text, CCD+/PPD+
    8  Batch Control       ┘
    9  File Control
    9999…  padding, so the record count is a multiple of the blocking factor (10)

Credits only: a vendor payment file pays out. A bank that wants a BALANCED file also gets an
offsetting debit to the company's own account in each batch.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

RECORD_SIZE = 94
BLOCKING_FACTOR = 10

# Transaction codes, by account type: a credit (a payment), a zero-dollar prenote of that
# credit, and a debit (the balancing offset).
_CREDIT = {"Checking": "22", "Savings": "32"}
_PRENOTE = {"Checking": "23", "Savings": "33"}
_DEBIT = {"Checking": "27", "Savings": "37"}

# What an alphanumeric NACHA field may hold: upper-case letters, digits, space and a small
# set of punctuation. Anything else (accents, emoji, smart quotes) is replaced, because a
# bank's ACH processor rejects the whole file on one bad byte.
_ALLOWED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 !\"&'()*+,-./:;<=>?@[\\]^_`{|}~#$%")


class NachaError(ValueError):
    """The input cannot make a valid file — raised with a message naming what to fix."""


def _alpha(value, width):
    text = "".join(ch if ch in _ALLOWED else " " for ch in str(value or "").upper())
    return text[:width].ljust(width)


def _num(value, width):
    digits = str(int(value))
    if len(digits) > width:
        raise NachaError(f"{value} does not fit in {width} digits")
    return digits.rjust(width, "0")


def _cents(amount) -> int:
    return int((Decimal(str(amount or 0)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _routing(rtn):
    rtn = "".join(ch for ch in str(rtn or "") if ch.isdigit())
    if len(rtn) != 9:
        raise NachaError(f"'{rtn}' is not a nine-digit routing number")
    return rtn


@dataclass
class NachaEntry:
    """One entry: a payment (`amount` > 0) or a prenote (`prenote=True`, amount 0)."""

    routing_number: str
    account_number: str
    account_type: str  # "Checking" | "Savings"
    amount: float
    name: str  # the payee, as the bank shows it (22)
    identification: str = ""  # our reference for the payee/payment (15)
    remittance: str = ""  # addenda text: the bills paid (80)
    individual: bool = False  # PPD (a person) instead of CCD (a business)
    prenote: bool = False


@dataclass
class NachaOriginator:
    """Who sends the file and how their bank identifies them. Values come from the bank's
    ACH origination agreement — banks differ, so none is guessed here."""

    immediate_destination: str  # the bank receiving the file: its routing number
    destination_name: str  # that bank's name (23)
    immediate_origin: str  # the company as the bank knows it (10): "1" + EIN, or bank-assigned
    origin_name: str  # the company's name (23)
    company_id: str  # Company Identification in each batch (10)
    company_name: str  # as it appears on the payee's statement (16)
    entry_description: str  # e.g. "VENDOR PAY" (10)
    odfi_routing: str  # the originating bank's routing number (its first 8 digits are used)
    balanced: bool = False
    offset_routing: str = ""  # the company account debited by a balancing offset
    offset_account: str = ""
    offset_account_type: str = "Checking"
    reference_code: str = ""  # free text in the file header (8)


@dataclass
class NachaFile:
    text: str
    entry_count: int
    total_credit_cents: int
    trace_numbers: list = field(default_factory=list)  # parallel to the entries passed in


def build_nacha(originator: NachaOriginator, entries, *, effective_date: date, created: datetime,
                file_id_modifier: str = "A") -> NachaFile:
    """Build the file. `entries` is a list of NachaEntry; prenotes and payments may mix.

    Returns the text (records joined by CRLF, as banks expect) and the trace number given
    to each entry, so the caller can store it against the payment it identifies.
    """
    if not entries:
        raise NachaError("a NACHA file needs at least one entry")
    if not (len(file_id_modifier) == 1 and file_id_modifier.isalnum()):
        raise NachaError("the file ID modifier is one letter or digit")
    destination = _routing(originator.immediate_destination)
    odfi8 = _routing(originator.odfi_routing)[:8]
    origin = "".join(ch for ch in str(originator.immediate_origin or "") if ch.isalnum())
    if not origin:
        raise NachaError("the immediate origin is required")
    if not originator.company_id:
        raise NachaError("the company identification is required")

    records = []
    records.append(
        "1"
        + "01"
        + " " + destination
        + origin.rjust(10)[:10]
        + created.strftime("%y%m%d")
        + created.strftime("%H%M")
        + file_id_modifier.upper()
        + "094"
        + "10"
        + "1"
        + _alpha(originator.destination_name, 23)
        + _alpha(originator.origin_name, 23)
        + _alpha(originator.reference_code, 8)
    )

    # One batch per Standard Entry Class, businesses first — keeping the caller's order
    # within each, so trace numbers follow the order payments were listed.
    groups = {"CCD": [], "PPD": []}
    for index, entry in enumerate(entries):
        groups["PPD" if entry.individual else "CCD"].append((index, entry))

    traces = [None] * len(entries)
    sequence = 0
    batch_number = 0
    file_entry_count = 0
    file_hash = 0
    file_debit = 0
    file_credit = 0

    for sec, members in groups.items():
        if not members:
            continue
        batch_number += 1
        service_class = "200" if originator.balanced else "220"
        records.append(
            "5"
            + service_class
            + _alpha(originator.company_name, 16)
            + _alpha("", 20)
            + _alpha(originator.company_id, 10)
            + sec
            + _alpha(originator.entry_description, 10)
            + _alpha("", 6)
            + effective_date.strftime("%y%m%d")
            + "   "
            + "1"
            + odfi8
            + _num(batch_number, 7)
        )
        batch_count = 0
        batch_hash = 0
        batch_credit = 0
        batch_debit = 0

        def detail(code, rdfi, account, cents, ident, name, addenda):
            nonlocal sequence
            sequence += 1
            trace = odfi8 + _num(sequence, 7)
            account = "".join(ch for ch in str(account or "") if ch.isalnum())
            if not account:
                raise NachaError(f"{name}: the account number is required")
            if len(account) > 17:
                raise NachaError(f"{name}: an account number is at most 17 characters")
            records.append(
                "6"
                + code
                + rdfi[:8]
                + rdfi[8]
                + _alpha(account, 17)
                + _num(cents, 10)
                + _alpha(ident, 15)
                + _alpha(name, 22)
                + "  "
                + ("1" if addenda else "0")
                + trace
            )
            if addenda:
                records.append(
                    "7"
                    + "05"
                    + _alpha(addenda, 80)
                    + "0001"
                    + trace[-7:]
                )
            return trace

        for index, entry in members:
            rdfi = _routing(entry.routing_number)
            account_type = entry.account_type if entry.account_type in _CREDIT else "Checking"
            cents = 0 if entry.prenote else _cents(entry.amount)
            if not entry.prenote and cents <= 0:
                raise NachaError(f"{entry.name}: a payment must be for more than zero")
            code = (_PRENOTE if entry.prenote else _CREDIT)[account_type]
            remittance = (entry.remittance or "").strip()
            traces[index] = detail(code, rdfi, entry.account_number, cents, entry.identification,
                                   entry.name, remittance)
            batch_count += 1 + (1 if remittance else 0)
            batch_hash += int(rdfi[:8])
            batch_credit += cents

        if originator.balanced and batch_credit:
            offset = _routing(originator.offset_routing)
            offset_type = originator.offset_account_type if originator.offset_account_type in _DEBIT else "Checking"
            detail(_DEBIT[offset_type], offset, originator.offset_account, batch_credit,
                   "", originator.company_name, "")
            batch_count += 1
            batch_hash += int(offset[:8])
            batch_debit += batch_credit

        records.append(
            "8"
            + service_class
            + _num(batch_count, 6)
            + _num(batch_hash % 10**10, 10)
            + _num(batch_debit, 12)
            + _num(batch_credit, 12)
            + _alpha(originator.company_id, 10)
            + " " * 19
            + " " * 6
            + odfi8
            + _num(batch_number, 7)
        )
        file_entry_count += batch_count
        file_hash += batch_hash
        file_debit += batch_debit
        file_credit += batch_credit

    record_count = len(records) + 1  # + the file control record
    block_count = -(-record_count // BLOCKING_FACTOR)
    records.append(
        "9"
        + _num(batch_number, 6)
        + _num(block_count, 6)
        + _num(file_entry_count, 8)
        + _num(file_hash % 10**10, 10)
        + _num(file_debit, 12)
        + _num(file_credit, 12)
        + " " * 39
    )
    records.extend(["9" * RECORD_SIZE] * (block_count * BLOCKING_FACTOR - record_count))

    for record in records:
        if len(record) != RECORD_SIZE:  # a builder bug, never a user error
            raise AssertionError(f"NACHA record is {len(record)} characters, not 94: {record!r}")
    return NachaFile(
        text="\r\n".join(records) + "\r\n",
        entry_count=len(entries),
        total_credit_cents=file_credit,
        trace_numbers=traces,
    )
