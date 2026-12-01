# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Bank statement file parsers — CSV, OFX (1.x SGML + 2.x XML) and ISO 20022 CAMT.053.

Each parser returns a plain ``ParsedStatement`` dict so the import wizard stays free of
file-format concerns. The prefix ``_`` keeps this file out of model discovery (it is a
plain helper, imported relatively by the wizard).

ParsedStatement shape::

    {
        "detected_format": "CSV" | "OFX" | "CAMT.053",
        "currency_code":   "USD" | None,      # ISO 4217, when the file states it
        "opening_balance": float | None,
        "closing_balance": float | None,
        "date_from":       datetime.date | None,
        "date_to":         datetime.date | None,
        "lines": [ {"date": date, "description": str, "reference": str, "amount": float}, ... ],
    }

``amount`` is signed: positive = money in (deposit/credit), negative = money out
(withdrawal/debit) — matching ``BankStatementLine.amount``.
"""

from fullfinity.engine.i18n import t
import csv
import io
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime


class BankImportError(Exception):
    """Raised for a malformed / unrecognisable statement file. The wizard converts
    this into a ``UserError`` (toast, no traceback) since it's user-fixable input."""


# --- shared value parsing -------------------------------------------------------------

# Ordered date formats tried against every date token (most specific / least ambiguous
# first). ISO leads; DD/MM before MM/DD is a deliberate bias — most of the world outside
# the US writes day-first, and the CSV wizard exposes an explicit override for the rest.
_DATE_FORMATS = [
    "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d",
    "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y",
    "%m/%d/%Y", "%m-%d-%Y", "%m.%d.%Y",
    "%d/%m/%y", "%d-%m-%y", "%m/%d/%y",
    "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y",
    "%d-%b-%Y", "%d-%b-%y",
]


def _parse_date(token, explicit_format=None):
    """Parse a date token, returning a ``date`` or ``None``. An OFX/CAMT datetime
    (``20240131120000`` / ``2024-01-31T12:00:00``) is truncated to its date part."""
    if not token:
        return None
    token = str(token).strip()
    if not token:
        return None
    if explicit_format:
        try:
            return datetime.strptime(token, explicit_format).date()
        except ValueError:
            pass
    # OFX compact datetime: YYYYMMDD[HHMMSS[.XXX]][TZ] — keep the leading 8 digits.
    digits = re.match(r"^(\d{8})(\d{6})?", token)
    if digits and len(token) >= 8 and token[:8].isdigit():
        try:
            return datetime.strptime(token[:8], "%Y%m%d").date()
        except ValueError:
            pass
    # ISO datetime: take the date component.
    iso = token.replace("T", " ").split(" ")[0].split("+")[0]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(iso, fmt).date()
        except ValueError:
            continue
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            continue
    return None


def _parse_amount(token):
    """Parse a monetary token into a signed float. Handles currency symbols, thousands
    separators, parenthesised negatives ``(1,234.56)``, trailing ``DR``/``CR`` markers,
    and both ``1,234.56`` (US/UK) and ``1.234,56`` (European) groupings."""
    if token is None:
        return None
    if isinstance(token, (int, float)):
        return float(token)
    s = str(token).strip()
    if not s:
        return None

    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1]

    # Trailing debit/credit markers (some CSVs express sign this way).
    upper = s.upper()
    if upper.endswith("DR") or upper.endswith("DB"):
        negative = True
        s = s[:-2]
    elif upper.endswith("CR"):
        s = s[:-2]

    # Strip everything that isn't a digit, separator or sign.
    s = re.sub(r"[^0-9,.\-+]", "", s).strip()
    if s in ("", "-", "+", ".", ","):
        return None
    if s.startswith("-"):
        negative = not negative
        s = s[1:]
    s = s.lstrip("+")

    # Decide the decimal separator. If both separators appear, the rightmost is decimal.
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")  # European: 1.234,56
        else:
            s = s.replace(",", "")                     # US/UK:    1,234.56
    elif "," in s:
        # Comma only: decimal if it looks like a fractional part (<=2 trailing digits
        # and a single comma), otherwise a thousands separator.
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    # Dot-only or plain integer needs no transformation.

    try:
        value = float(s)
    except ValueError:
        return None
    return -value if negative else value


# --- CSV ------------------------------------------------------------------------------

# Header keyword banks for auto-detection (lowercased substring match, first wins).
_CSV_HEADER_HINTS = {
    "date": ["transaction date", "posting date", "value date", "booking date", "date"],
    "description": [
        "description", "narrative", "details", "memo", "payee", "particulars",
        "transaction details", "name", "remittance", "notes",
    ],
    "amount": ["amount", "value", "transaction amount"],
    "debit": ["debit", "withdrawal", "paid out", "money out", "outgoing", "dr amount"],
    "credit": ["credit", "deposit", "paid in", "money in", "incoming", "cr amount"],
    "reference": ["reference", "ref", "cheque", "check", "transaction id", "fitid", "trn"],
}


def _match_column(fieldnames, hints, override=None):
    """Resolve a logical column to an actual header. An explicit ``override`` (exact,
    case-insensitive) wins; otherwise the first header containing any hint substring."""
    if not fieldnames:
        return None
    lowered = {(fn or "").strip().lower(): fn for fn in fieldnames}
    if override:
        ov = override.strip().lower()
        if ov in lowered:
            return lowered[ov]
        raise BankImportError(
            t("Column '{column}' not found. Available: {available}", column=override, available=", ".join(fieldnames))
        )
    for hint in hints:
        for low, original in lowered.items():
            if hint in low:
                return original
    return None


def parse_csv(content, options=None):
    """Parse a delimited bank export. ``options`` may carry explicit column-name
    overrides (``date_col``/``description_col``/``amount_col``/``debit_col``/
    ``credit_col``/``reference_col``) and a ``date_format`` — all optional; sensible
    auto-detection runs when they're absent."""
    options = options or {}
    text = content.lstrip("﻿")  # strip UTF-8 BOM if present

    try:
        sample = text[:4096]
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel  # default to comma

    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    fieldnames = reader.fieldnames
    if not fieldnames:
        raise BankImportError(t("CSV has no header row."))

    date_col = _match_column(fieldnames, _CSV_HEADER_HINTS["date"], options.get("date_col"))
    desc_col = _match_column(fieldnames, _CSV_HEADER_HINTS["description"], options.get("description_col"))
    ref_col = _match_column(fieldnames, _CSV_HEADER_HINTS["reference"], options.get("reference_col"))
    amount_col = _match_column(fieldnames, _CSV_HEADER_HINTS["amount"], options.get("amount_col"))
    debit_col = _match_column(fieldnames, _CSV_HEADER_HINTS["debit"], options.get("debit_col"))
    credit_col = _match_column(fieldnames, _CSV_HEADER_HINTS["credit"], options.get("credit_col"))

    if not date_col:
        raise BankImportError(
            t(
                "Could not find a Date column. Set the Date column name explicitly. "
                "Available columns: {available}",
                available=", ".join(fieldnames),
            )
        )
    if not amount_col and not (debit_col or credit_col):
        raise BankImportError(
            t(
                "Could not find an Amount column (or a Debit/Credit pair). Available columns: {available}",
                available=", ".join(fieldnames),
            )
        )

    date_format = options.get("date_format") or None
    lines = []
    for row_num, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values()):
            continue  # blank line

        dt = _parse_date(row.get(date_col), date_format)
        if not dt:
            raise BankImportError(
                t(
                    "Row {row}: could not parse date '{value}'. Set the date format explicitly if "
                    "your bank uses an unusual layout.",
                    row=row_num,
                    value=row.get(date_col),
                )
            )

        if amount_col:
            amount = _parse_amount(row.get(amount_col))
        else:
            debit = _parse_amount(row.get(debit_col)) if debit_col else None
            credit = _parse_amount(row.get(credit_col)) if credit_col else None
            # Debit/credit columns hold positive magnitudes; combine into a signed amount.
            amount = (abs(credit) if credit else 0.0) - (abs(debit) if debit else 0.0)
        if amount is None:
            continue  # a row with no monetary value (e.g. a balance-only line)

        lines.append(
            {
                "date": dt,
                "description": (row.get(desc_col) or "").strip() if desc_col else "",
                "reference": (row.get(ref_col) or "").strip() if ref_col else "",
                "amount": amount,
            }
        )

    if not lines:
        raise BankImportError(t("No transaction rows found in the CSV."))

    dates = [l["date"] for l in lines]
    return {
        "detected_format": "CSV",
        "currency_code": None,
        "opening_balance": None,
        "closing_balance": None,
        "date_from": min(dates),
        "date_to": max(dates),
        "lines": lines,
    }


# --- OFX (Open Financial Exchange, 1.x SGML and 2.x XML) -------------------------------

def _ofx_leaf(block, tag):
    """Extract a leaf value from an OFX fragment. Works for both SGML (unclosed leaf
    tags — value runs to the next tag/newline) and XML (``<T>v</T>``)."""
    m = re.search(rf"<{tag}>([^<\r\n]*)", block, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def parse_ofx(content):
    """Parse OFX 1.x (SGML) and 2.x (XML). Reads bank & credit-card statement bodies."""
    if "<OFX>" not in content.upper():
        raise BankImportError(t("Not a recognisable OFX file (missing <OFX>)."))

    body = content[content.upper().index("<OFX>"):]

    currency = _ofx_leaf(body, "CURDEF") or None

    # Statement-level period and closing balance.
    date_from = _parse_date(_ofx_leaf(body, "DTSTART"))
    date_to = _parse_date(_ofx_leaf(body, "DTEND"))
    ledger_match = re.search(r"<LEDGERBAL>(.*?)</LEDGERBAL>", body, re.IGNORECASE | re.DOTALL)
    closing_balance = None
    if ledger_match:
        closing_balance = _parse_amount(_ofx_leaf(ledger_match.group(1), "BALAMT"))
        if not date_to:
            date_to = _parse_date(_ofx_leaf(ledger_match.group(1), "DTASOF"))

    lines = []
    for block in re.findall(r"<STMTTRN>(.*?)</STMTTRN>", body, re.IGNORECASE | re.DOTALL):
        dt = _parse_date(_ofx_leaf(block, "DTPOSTED")) or _parse_date(_ofx_leaf(block, "DTUSER"))
        amount = _parse_amount(_ofx_leaf(block, "TRNAMT"))
        if dt is None or amount is None:
            continue
        name = _ofx_leaf(block, "NAME")
        memo = _ofx_leaf(block, "MEMO")
        description = " - ".join([p for p in (name, memo) if p]) or ""
        reference = _ofx_leaf(block, "FITID") or _ofx_leaf(block, "CHECKNUM") or _ofx_leaf(block, "REFNUM")
        lines.append({"date": dt, "description": description, "reference": reference, "amount": amount})

    if not lines:
        raise BankImportError(t("No transactions (<STMTTRN>) found in the OFX file."))

    dates = [l["date"] for l in lines]
    return {
        "detected_format": "OFX",
        "currency_code": currency,
        "opening_balance": None,
        "closing_balance": closing_balance,
        "date_from": date_from or min(dates),
        "date_to": date_to or max(dates),
        "lines": lines,
    }


# --- CAMT.053 (ISO 20022 bank-to-customer statement) ----------------------------------

def _local(tag):
    """Strip an XML namespace: ``{urn:...}Ntry`` -> ``Ntry``."""
    return tag.rsplit("}", 1)[-1]


def _find(el, path):
    """Namespace-agnostic descendant search by local names (``a/b/c``). Returns the
    first match or ``None``."""
    names = path.split("/")
    current = [el]
    for name in names:
        nxt = []
        for node in current:
            nxt.extend(child for child in list(node) if _local(child.tag) == name)
        if not nxt:
            return None
        current = nxt
    return current[0]


def _findall(el, name):
    return [child for child in el.iter() if _local(child.tag) == name]


def _text(el, path):
    node = _find(el, path)
    return node.text.strip() if node is not None and node.text else ""


def parse_camt(content):
    """Parse ISO 20022 CAMT.053 (``BkToCstmrStmt``). Aggregates every ``<Stmt>`` in the
    document; opening/closing balances come from the ``OPBD``/``CLBD`` balance codes."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise BankImportError(t("Invalid CAMT XML: {error}", error=exc))

    statements = _findall(root, "Stmt")
    if not statements:
        raise BankImportError(t("Not a CAMT.053 statement (no <Stmt> element found)."))

    currency = None
    opening_balance = None
    closing_balance = None
    date_from = None
    date_to = None
    lines = []

    for stmt in statements:
        # Currency: account ccy, else the first entry amount's Ccy attribute.
        acct = _find(stmt, "Acct")
        if acct is not None and not currency:
            currency = _text(acct, "Ccy") or currency

        # Statement period.
        frto = _find(stmt, "FrToDt")
        if frto is not None:
            df = _parse_date(_text(frto, "FrDt") or _text(frto, "FrDtTm"))
            dtt = _parse_date(_text(frto, "ToDt") or _text(frto, "ToDtTm"))
            if df and (date_from is None or df < date_from):
                date_from = df
            if dtt and (date_to is None or dtt > date_to):
                date_to = dtt

        # Balances: OPBD = opening booked, CLBD = closing booked.
        for bal in _findall(stmt, "Bal"):
            code = _text(bal, "Tp/CdOrPrtry/Cd").upper()
            amt_node = _find(bal, "Amt")
            if amt_node is None:
                continue
            if not currency and amt_node.get("Ccy"):
                currency = amt_node.get("Ccy")
            value = _parse_amount(amt_node.text)
            if value is None:
                continue
            sign = -1 if _text(bal, "CdtDbtInd").upper() == "DBIT" else 1
            value = abs(value) * sign
            if code == "OPBD" and opening_balance is None:
                opening_balance = value
            elif code == "CLBD":
                closing_balance = value

        # Entries.
        for ntry in _findall(stmt, "Ntry"):
            amt_node = _find(ntry, "Amt")
            if amt_node is None:
                continue
            magnitude = _parse_amount(amt_node.text)
            if magnitude is None:
                continue
            if not currency and amt_node.get("Ccy"):
                currency = amt_node.get("Ccy")
            sign = -1 if _text(ntry, "CdtDbtInd").upper() == "DBIT" else 1
            amount = abs(magnitude) * sign

            dt = _parse_date(_text(ntry, "BookgDt/Dt") or _text(ntry, "BookgDt/DtTm"))
            dt = dt or _parse_date(_text(ntry, "ValDt/Dt") or _text(ntry, "ValDt/DtTm"))
            if dt is None:
                continue

            # Description: unstructured remittance info, else additional entry info.
            description = ""
            rmt = _find(ntry, "NtryDtls/TxDtls/RmtInf/Ustrd")
            if rmt is not None and rmt.text:
                description = rmt.text.strip()
            if not description:
                description = _text(ntry, "AddtlNtryInf")
            reference = _text(ntry, "NtryDtls/TxDtls/Refs/AcctSvcrRef") or _text(ntry, "AcctSvcrRef")

            lines.append(
                {"date": dt, "description": description, "reference": reference, "amount": amount}
            )

    if not lines:
        raise BankImportError(t("No booked entries (<Ntry>) found in the CAMT file."))

    dates = [l["date"] for l in lines]
    return {
        "detected_format": "CAMT.053",
        "currency_code": currency,
        "opening_balance": opening_balance,
        "closing_balance": closing_balance,
        "date_from": date_from or min(dates),
        "date_to": date_to or max(dates),
        "lines": lines,
    }


# --- dispatch -------------------------------------------------------------------------

def detect_format(filename, content):
    """Best-effort format sniff from extension first, then content shape."""
    name = (filename or "").lower()
    if name.endswith((".ofx", ".qfx")):
        return "OFX"
    if name.endswith((".xml", ".camt", ".053")):
        return "CAMT.053"
    if name.endswith((".csv", ".txt", ".tsv")):
        return "CSV"

    head = content[:2048].lstrip().upper()
    if "OFXHEADER" in head or "<OFX>" in head:
        return "OFX"
    if "<DOCUMENT" in head and ("CAMT" in head or "BKTOCSTMRSTMT" in head):
        return "CAMT.053"
    if head.startswith("<?XML") or head.startswith("<"):
        return "CAMT.053"
    return "CSV"


def parse_bank_file(filename, content, file_format="Auto-detect", csv_options=None):
    """Top-level entry: resolve the format then delegate to the matching parser.
    ``content`` is the decoded file text."""
    fmt = file_format if file_format and file_format != "Auto-detect" else detect_format(filename, content)
    if fmt == "OFX":
        return parse_ofx(content)
    if fmt == "CAMT.053":
        return parse_camt(content)
    if fmt == "CSV":
        return parse_csv(content, csv_options)
    raise BankImportError(t("Unsupported format: {format}", format=fmt))
