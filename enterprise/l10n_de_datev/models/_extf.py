# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The DATEV format (EXTF, version 700) as bytes: header record, column line, records.

Three categories are written: Buchungsstapel (21, format version 13 — 125 columns),
Kontenbeschriftungen (20, version 3 — 4 columns) and Debitoren/Kreditoren (16, version 5
— 254 columns). Every file is Windows-1252, fields separated by ``;``, text in double
quotes (a quote inside doubled), amounts with a decimal comma and no grouping, dates as
DDMM in a posting and YYYYMMDD in the header, lines ending in CRLF.

Nothing here touches the database: the export wizard hands in plain values, so the
format can be checked byte for byte on its own. Field lengths and characters are the
format's; a value that breaks one is reported by the caller (it knows which record the
value came from), except free text, which the format lets us shorten.
"""

import re
import unicodedata
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

ENCODING = "cp1252"
VERSION = 700

BOOKINGS = 21
ACCOUNT_LABELS = 20
PERSONAL_ACCOUNTS = 16

FORMAT_NAMES = {
    BOOKINGS: "Buchungsstapel",
    ACCOUNT_LABELS: "Kontenbeschriftungen",
    PERSONAL_ACCOUNTS: "Debitoren/Kreditoren",
}
FORMAT_VERSIONS = {BOOKINGS: 13, ACCOUNT_LABELS: 3, PERSONAL_ACCOUNTS: 5}

# Header ranges (fields 11, 12, 14).
CONSULTANT_RANGE = (1001, 9999999)
CLIENT_RANGE = (1, 99999)
ACCOUNT_LENGTH_RANGE = (4, 8)

# Field lengths of a posting.
AMOUNT_DIGITS = 10          # Umsatz: up to 10 digits before the comma, 2 after
DOCUMENT_FIELD_LENGTH = 36  # Belegfeld 1
TEXT_LENGTH = 60            # Buchungstext
VAT_ID_LENGTH = 15          # EU-Land u. UStID: country prefix + number
HEADER_TITLE_LENGTH = 30    # Bezeichnung
EXPORTED_BY_LENGTH = 25     # Exportiert von

# Belegfeld 1 is the open-item key DATEV matches a payment to its invoice by, so its
# characters are the format's: letters, digits and $ & % * + - /.
_DOCUMENT_FIELD_OK = re.compile(r"[A-Za-z0-9$&%*+\-/]*")
_DOCUMENT_FIELD_BAD = re.compile(r"[^A-Za-z0-9$&%*+\-/]")
_UMLAUTS = (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("Ä", "AE"), ("Ö", "OE"), ("Ü", "UE"), ("ß", "ss"))

CENT = Decimal("0.01")

# The 125 columns of a Buchungsstapel, format version 13, in the format's order.
BOOKING_COLUMNS = (
    "Umsatz (ohne Soll/Haben-Kz)",
    "Soll/Haben-Kennzeichen",
    "WKZ Umsatz",
    "Kurs",
    "Basis-Umsatz",
    "WKZ Basis-Umsatz",
    "Konto",
    "Gegenkonto (ohne BU-Schlüssel)",
    "BU-Schlüssel",
    "Belegdatum",
    "Belegfeld 1",
    "Belegfeld 2",
    "Skonto",
    "Buchungstext",
    "Postensperre",
    "Diverse Adressnummer",
    "Geschäftspartnerbank",
    "Sachverhalt",
    "Zinssperre",
    "Beleglink",
    *(name for n in range(1, 9) for name in (f"Beleginfo - Art {n}", f"Beleginfo - Inhalt {n}")),
    "KOST1 - Kostenstelle",
    "KOST2 - Kostenstelle",
    "Kost-Menge",
    "EU-Land u. UStID (Bestimmung)",
    "EU-Steuersatz (Bestimmung)",
    "Abw. Versteuerungsart",
    "Sachverhalt L+L",
    "Funktionsergänzung L+L",
    "BU 49 Hauptfunktionstyp",
    "BU 49 Hauptfunktionsnummer",
    "BU 49 Funktionsergänzung",
    *(name for n in range(1, 21) for name in (f"Zusatzinformation - Art {n}", f"Zusatzinformation - Inhalt {n}")),
    "Stück",
    "Gewicht",
    "Zahlweise",
    "Forderungsart",
    "Veranlagungsjahr",
    "Zugeordnete Fälligkeit",
    "Skontotyp",
    "Auftragsnummer",
    "Buchungstyp",
    "USt-Schlüssel (Anzahlungen)",
    "EU-Land (Anzahlungen)",
    "Sachverhalt L+L (Anzahlungen)",
    "EU-Steuersatz (Anzahlungen)",
    "Erlöskonto (Anzahlungen)",
    "Herkunft-Kz",
    "Buchungs GUID",
    "KOST-Datum",
    "SEPA-Mandatsreferenz",
    "Skontosperre",
    "Gesellschaftername",
    "Beteiligtennummer",
    "Identifikationsnummer",
    "Zeichnernummer",
    "Postensperre bis",
    "Bezeichnung SoBil-Sachverhalt",
    "Kennzeichen SoBil-Buchung",
    "Festschreibung",
    "Leistungsdatum",
    "Datum Zuord. Steuerperiode",
    "Fälligkeit",
    "Generalumkehr (GU)",
    "Steuersatz",
    "Land",
    "Abrechnungsreferenz",
    "BVV-Position",
    "EU-Land u. UStID (Ursprung)",
    "EU-Steuersatz (Ursprung)",
    "Abw. Skontokonto",
)
_BOOKING_INDEX = {name: index for index, name in enumerate(BOOKING_COLUMNS)}

LABEL_COLUMNS = ("Konto", "Kontenbeschriftung", "Sprach-ID", "Kontenbeschriftung lang")
LABEL_LENGTH = 40
LONG_LABEL_LENGTH = 300


def _bank_columns(n):
    return (
        f"Bankleitzahl {n}", f"Bankbezeichnung {n}", f"Bankkonto-Nummer {n}", f"Länderkennzeichen {n}",
        f"IBAN {n}", f"Leerfeld {n}", f"SWIFT-Code {n}", f"Abw. Kontoinhaber {n}",
        f"Kennz. Haupt-Bankverb. {n}", f"Bankverb. {n} Gültig von", f"Bankverb. {n} Gültig bis",
    )


# The 254 columns of Debitoren/Kreditoren, format version 5, in the format's order.
PERSONAL_COLUMNS = (
    "Konto",
    "Name (Adressatentyp Unternehmen)",
    "Unternehmensgegenstand",
    "Name (Adressatentyp natürl. Person)",
    "Vorname (Adressatentyp natürl. Person)",
    "Name (Adressatentyp keine Angabe)",
    "Adressatentyp",
    "Kurzbezeichnung",
    "EU-Land",
    "EU-USt-IdNr.",
    "Anrede",
    "Titel/Akad. Grad",
    "Adelstitel",
    "Namensvorsatz",
    "Adressart",
    "Straße",
    "Postfach",
    "Postleitzahl",
    "Ort",
    "Land",
    "Versandzusatz",
    "Adresszusatz",
    "Abweichende Anrede",
    "Abw. Zustellbezeichnung 1",
    "Abw. Zustellbezeichnung 2",
    "Kennz. Korrespondenzadresse",
    "Adresse Gültig von",
    "Adresse Gültig bis",
    "Telefon",
    "Bemerkung (Telefon)",
    "Telefon Geschäftsleitung",
    "Bemerkung (Telefon GL)",
    "E-Mail",
    "Bemerkung (E-Mail)",
    "Internet",
    "Bemerkung (Internet)",
    "Fax",
    "Bemerkung (Fax)",
    "Sonstige",
    "Bemerkung (Sonstige)",
    *(name for n in range(1, 6) for name in _bank_columns(n)),
    "Leerfeld 11",
    "Briefanrede",
    "Grußformel",
    "Kundennummer",
    "Steuernummer",
    "Sprache",
    "Ansprechpartner",
    "Vertreter",
    "Sachbearbeiter",
    "Diverse-Konto",
    "Ausgabeziel",
    "Währungssteuerung",
    "Kreditlimit (Debitor)",
    "Zahlungsbedingung",
    "Fälligkeit in Tagen (Debitor)",
    "Skonto in Prozent (Debitor)",
    "Kreditoren-Ziel 1 (Tage)",
    "Kreditoren-Skonto 1 (%)",
    "Kreditoren-Ziel 2 (Tage)",
    "Kreditoren-Skonto 2 (%)",
    "Kreditoren-Ziel 3 Brutto (Tage)",
    "Kreditoren-Ziel 4 (Tage)",
    "Kreditoren-Skonto 4 (%)",
    "Kreditoren-Ziel 5 (Tage)",
    "Kreditoren-Skonto 5 (%)",
    "Mahnung",
    "Kontoauszug",
    "Mahntext",
    "Mahntext 2",
    "Mahntext 3",
    "Kontoauszugstext",
    "Mahnlimit Betrag",
    "Mahnlimit %",
    "Zinsberechnung",
    "Mahnzinssatz 1",
    "Mahnzinssatz 2",
    "Mahnzinssatz 3",
    "Lastschrift",
    "Verfahren",
    "Mandantenbank",
    "Zahlungsträger",
    *(f"Indiv. Feld {n}" for n in range(1, 16)),
    "Abweichende Anrede (Rechnungsadresse)",
    "Adressart (Rechnungsadresse)",
    "Straße (Rechnungsadresse)",
    "Postfach (Rechnungsadresse)",
    "Postleitzahl (Rechnungsadresse)",
    "Ort (Rechnungsadresse)",
    "Land (Rechnungsadresse)",
    "Versandzusatz (Rechnungsadresse)",
    "Adresszusatz (Rechnungsadresse)",
    "Abw. Zustellbezeichnung 1 (Rechnungsadresse)",
    "Abw. Zustellbezeichnung 2 (Rechnungsadresse)",
    "Adresse Gültig von (Rechnungsadresse)",
    "Adresse Gültig bis (Rechnungsadresse)",
    *(name for n in range(6, 11) for name in _bank_columns(n)),
    "Nummer Fremdsystem",
    "Insolvent",
    *(f"SEPA-Mandatsreferenz {n}" for n in range(1, 11)),
    "Verknüpftes OPOS-Konto",
    "Mahnsperre bis",
    "Lastschriftsperre bis",
    "Zahlungssperre bis",
    "Gebührenberechnung",
    "Mahngebühr 1",
    "Mahngebühr 2",
    "Mahngebühr 3",
    "Pauschalberechnung",
    "Verzugspauschale 1",
    "Verzugspauschale 2",
    "Verzugspauschale 3",
    "Alternativer Suchname",
    "Status",
    "Anschrift manuell geändert (Korrespondenzadresse)",
    "Anschrift individuell (Korrespondenzadresse)",
    "Anschrift manuell geändert (Rechnungsadresse)",
    "Anschrift individuell (Rechnungsadresse)",
    "Fristberechnung bei Debitor",
    "Mahnfrist 1",
    "Mahnfrist 2",
    "Mahnfrist 3",
    "Letzte Frist",
)
_PERSONAL_INDEX = {name: index for index, name in enumerate(PERSONAL_COLUMNS)}

# Lengths of the personal-account fields written (Debitoren/Kreditoren, version 5).
PERSONAL_LENGTHS = {
    "Name (Adressatentyp Unternehmen)": 50,
    "Name (Adressatentyp keine Angabe)": 50,
    "Kurzbezeichnung": 15,
    "EU-Land": 2,
    "EU-USt-IdNr.": 13,
    "Straße": 36,
    "Postleitzahl": 10,
    "Ort": 30,
    "Land": 2,
    "Telefon": 60,
    "E-Mail": 60,
    "Internet": 60,
    "Kundennummer": 15,
}

# Adressatentyp of a personal account.
ADDRESSEE_NONE = "0"
ADDRESSEE_COMPANY = "2"

# EU member states as a VAT id prefixes them (Greece is EL; Northern Ireland XI).
EU_VAT_PREFIXES = frozenset(
    "AT BE BG CY CZ DE DK EE EL ES FI FR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK XI".split()
)
_VAT_ID = re.compile(r"([A-Z]{2})([0-9A-Z+*]{2,13})")


# --- values ------------------------------------------------------------------------------

def money(value) -> Decimal:
    """A ledger figure (a float off a Monetary field) as an exact Decimal in cents."""
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def amount(value: Decimal) -> str:
    """An amount as the format writes it: two decimals, decimal comma, no grouping."""
    return f"{value.quantize(CENT, rounding=ROUND_HALF_UP):.2f}".replace(".", ",")


def rate(value: Decimal) -> str:
    """Kurs: six decimals, decimal comma."""
    return f"{value.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP):.6f}".replace(".", ",")


def amount_fits(value: Decimal) -> bool:
    """Whether a positive amount fits Umsatz (10 digits before the comma)."""
    return Decimal(0) < value < Decimal(10) ** AMOUNT_DIGITS


def _encodable(char: str) -> bool:
    try:
        char.encode(ENCODING)
    except UnicodeEncodeError:
        return False
    return True


def clean_text(value, limit: int | None = None) -> str:
    """Free text on one line in the characters of Windows-1252 — what the code page lacks
    is written without its accents, or as ``?`` — cut to ``limit`` characters."""
    text = " ".join(str(value or "").split())
    text = "".join(
        char if _encodable(char)
        else "".join(part for part in unicodedata.normalize("NFKD", char) if _encodable(part)) or "?"
        for char in text
    )
    return text[:limit] if limit else text


def document_field(value) -> str:
    """Belegfeld 1 from a document number: umlauts spelled out and any character the
    field does not take replaced by ``-`` (``RE 2026.001`` → ``RE-2026-001``). The same
    number always gives the same field, so an invoice and the payment citing it still
    match as open items in DATEV."""
    text = str(value or "").strip()
    for umlaut, ascii_ in _UMLAUTS:
        text = text.replace(umlaut, ascii_)
    return _DOCUMENT_FIELD_BAD.sub("-", text)


def document_field_ok(value: str) -> bool:
    return len(value) <= DOCUMENT_FIELD_LENGTH and _DOCUMENT_FIELD_OK.fullmatch(value) is not None


def split_vat_id(value) -> tuple:
    """(country, number) of an EU VAT id, or ("", "") when ``value`` is none."""
    text = re.sub(r"[\s.\-]", "", str(value or "")).upper()
    match = _VAT_ID.fullmatch(text)
    if match is None or match.group(1) not in EU_VAT_PREFIXES:
        return "", ""
    return match.group(1), match.group(2)


def quoted(value) -> str:
    return '"' + str(value).replace('"', '""') + '"'


def _text_cell(value) -> str:
    # An empty text field is written empty, not as "": DATEV's reserved fields must be.
    return quoted(value) if value not in (None, "") else ""


# --- lines -------------------------------------------------------------------------------

def header_line(
    category: int,
    *,
    created: datetime,
    exported_by: str,
    consultant: int,
    client: int,
    fiscal_year_start: date,
    account_length: int,
    title: str,
    chart: str,
    date_from: date | None = None,
    date_to: date | None = None,
    locked: bool = False,
    currency: str = "EUR",
) -> str:
    """Line 1 of a file: the 31 fields of the header record."""
    bookings = category == BOOKINGS
    fields = [
        quoted("EXTF"),                                   # 1 DATEV-Format-KZ
        str(VERSION),                                     # 2 Versionsnummer
        str(category),                                    # 3 Formatkategorie
        quoted(FORMAT_NAMES[category]),                   # 4 Formatname
        str(FORMAT_VERSIONS[category]),                   # 5 Formatversion
        f"{created:%Y%m%d%H%M%S}{created.microsecond // 1000:03d}",  # 6 Erzeugt am
        "",                                               # 7 Importiert (set by DATEV)
        quoted("FF"),                                     # 8 Herkunft
        quoted(clean_text(exported_by, EXPORTED_BY_LENGTH)),  # 9 Exportiert von
        "",                                               # 10 Importiert von (set by DATEV)
        str(consultant),                                  # 11 Beraternummer
        str(client),                                      # 12 Mandantennummer
        f"{fiscal_year_start:%Y%m%d}",                    # 13 WJ-Beginn
        str(account_length),                              # 14 Sachkontenlänge
        f"{date_from:%Y%m%d}" if bookings else "",        # 15 Datum vom
        f"{date_to:%Y%m%d}" if bookings else "",          # 16 Datum bis
        quoted(clean_text(title, HEADER_TITLE_LENGTH)),   # 17 Bezeichnung
        "",                                               # 18 Diktatkürzel
        "1" if bookings else "",                          # 19 Buchungstyp: Finanzbuchführung
        "0" if bookings else "",                          # 20 Rechnungslegungszweck: unabhängig
        ("1" if locked else "0") if bookings else "",     # 21 Festschreibung
        quoted(currency) if bookings else "",             # 22 WKZ
        "",                                               # 23 reserviert
        "",                                               # 24 Derivatskennzeichen
        "",                                               # 25 reserviert
        "",                                               # 26 reserviert
        quoted(chart),                                    # 27 SKR
        "",                                               # 28 Branchen-Lösungs-ID
        "",                                               # 29 reserviert
        "",                                               # 30 reserviert
        "",                                               # 31 Anwendungsinformation
    ]
    return ";".join(fields)


def booking_line(record: dict) -> str:
    """One posting. ``record`` holds the values by column name; text columns are quoted,
    numbers and dates written as they are."""
    cells = [""] * len(BOOKING_COLUMNS)
    numeric = {"Umsatz (ohne Soll/Haben-Kz)", "Kurs", "Basis-Umsatz", "Konto",
               "Gegenkonto (ohne BU-Schlüssel)", "Belegdatum", "Steuersatz", "Festschreibung",
               "Leistungsdatum", "Generalumkehr (GU)"}
    for column, value in record.items():
        if value in (None, ""):
            continue
        cells[_BOOKING_INDEX[column]] = str(value) if column in numeric else quoted(value)
    return ";".join(cells)


def label_line(number: str, label: str) -> str:
    label = clean_text(label)
    return ";".join((number, quoted(label[:LABEL_LENGTH]), quoted("de-DE"), quoted(label[:LONG_LABEL_LENGTH])))


def personal_line(values: dict) -> str:
    """One personal account; ``values`` by column name, the account number unquoted."""
    cells = [""] * len(PERSONAL_COLUMNS)
    for column, value in values.items():
        if value in (None, ""):
            continue
        if column == "Konto":
            cells[0] = str(value)
            continue
        limit = PERSONAL_LENGTHS.get(column)
        cells[_PERSONAL_INDEX[column]] = _text_cell(clean_text(value, limit))
    return ";".join(cells)


def encode(lines: list) -> bytes:
    """The file: every line ended by CRLF, in Windows-1252."""
    return ("\r\n".join(lines) + "\r\n").encode(ENCODING)
