# SPDX-License-Identifier: Apache-2.0
"""Tax audit data export — the books of one company for one period, handed to a German tax
auditor on a data carrier (§ 147 Abs. 6 AO, "Datenzugriff" by "Datenträgerüberlassung").

A ZIP holding CSV tables and the `index.xml` that describes them in the GDPdU description
standard, with the official DTD beside it — what the auditor's software (IDEA) imports in
one step. The tables (see `_tables`):

    Sachkonten            the chart of accounts, with THIS company's account numbers
    Steuern               the taxes the bookings and documents use
    Geschaeftspartner     the customers and vendors the bookings, documents and payments name
    Buchungen             journal entries (posted and cancelled; a cancellation is a trace
                          that stays)
    Buchungszeilen        their items: account, partner, debit, credit, tax
    Belege                invoices, bills, credit and debit notes that were issued
    Belegpositionen       their lines
    Belegpositionssteuern which taxes each line carries
    Zahlungen             payments
    Ausgleiche            which items settled which (open-item matching)

Everything is read through the ORM as the person exporting, acting for the chosen company
(`as_company`), so it is exactly that company's books — never another's — and an export
the reader may not see is refused rather than returned incomplete.
"""
import base64
import io
import os
import re
import zipfile
from datetime import date

from fullfinity.engine.base import *

from . import _gdpdu
from ._gdpdu import ForeignKey, Table, day, numeric, text

# The states in which an entry, document or payment is part of the books. A draft is not a
# booking yet; a cancelled one stays, flagged, because its cancellation must remain visible.
_BOOKED = ["Posted", "Cancelled"]

_DTD_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "gdpdu", _gdpdu.DTD_NAME)


async def _last_year_start():
    """The first day of last calendar year, in the company's own day."""
    return date((await company_today()).year - 1, 1, 1)


async def _last_year_end():
    return date((await company_today()).year - 1, 12, 31)


def _tables():
    """The table layouts. Column and table names are the export's own, in German — the
    language of the audit — and every reference between tables is a declared foreign key."""
    accounts = Table(
        "sachkonten.csv", "Sachkonten", "Kontenplan (Sachkonten) mit den Kontonummern des Unternehmens",
        [numeric("KONTO_ID", "Interne Kennung des Kontos")],
        [
            text("KONTONUMMER", "Kontonummer"),
            text("BEZEICHNUNG", "Kontobezeichnung"),
            text("KONTOART", "Kontoart"),
            text("ABSTIMMBAR", "Offene-Posten-Konto (J/N)"),
        ],
    )
    taxes = Table(
        "steuern.csv", "Steuern", "Steuerschlüssel (Umsatzsteuer und Vorsteuer)",
        [numeric("STEUER_ID", "Interne Kennung der Steuer")],
        [
            text("BEZEICHNUNG", "Bezeichnung"),
            numeric("STEUERSATZ", "Steuersatz in Prozent", 4),
            text("BERECHNUNG", "Berechnung (Exclusive = netto, Inclusive = brutto)"),
            text("ANWENDUNG", "Anwendung (Sale = Verkauf, Purchase = Einkauf, Both = beide)"),
            text("STEUERKATEGORIE", "Umsatzsteuerliche Behandlung"),
            text("BEFREIUNGSGRUND", "Grund der Steuerbefreiung"),
            text("BEFREIUNGSCODE", "Code des Befreiungsgrundes (VATEX)"),
        ],
    )
    partners = Table(
        "geschaeftspartner.csv", "Geschaeftspartner", "Kunden und Lieferanten (Debitoren und Kreditoren)",
        [numeric("PARTNER_ID", "Interne Kennung des Geschäftspartners")],
        [
            text("NAME", "Name"),
            text("STRASSE", "Straße"),
            text("ADRESSZUSATZ", "Adresszusatz"),
            text("PLZ", "Postleitzahl"),
            text("ORT", "Ort"),
            text("LAND", "Land (ISO 3166-1 Alpha-2)"),
            text("UST_IDNR", "Umsatzsteuer-Identifikationsnummer"),
            text("KUNDE", "Kunde (J/N)"),
            text("LIEFERANT", "Lieferant (J/N)"),
            text("EMAIL", "E-Mail"),
            text("TELEFON", "Telefon"),
        ],
    )
    entries = Table(
        "buchungen.csv", "Buchungen", "Buchungssätze (Journal), gebucht und storniert",
        [numeric("BUCHUNG_ID", "Interne Kennung der Buchung")],
        [
            text("BUCHUNGSNUMMER", "Buchungsnummer"),
            day("BUCHUNGSDATUM", "Buchungsdatum (Belegdatum)"),
            text("JOURNAL", "Journal"),
            text("JOURNALART", "Art des Journals"),
            text("REFERENZ", "Referenz (Belegnummer)"),
            text("BUCHUNGSTEXT", "Buchungstext"),
            text("STATUS", "Status (Posted = gebucht, Cancelled = storniert)"),
            text("STORNIERT_MIT", "Storniert zusammen mit Beleg"),
            numeric("SOLL_SUMME", "Summe Soll in Hauswährung", 2),
            numeric("HABEN_SUMME", "Summe Haben in Hauswährung", 2),
            text("HAUSWAEHRUNG", "Hauswährung"),
            day("ERFASST_AM", "Erfassungsdatum"),
            text("ERFASST_UM", "Erfassungszeit (UTC, HH:MM:SS)"),
            text("ERFASST_VON", "Erfasst von"),
        ],
    )
    items = Table(
        "buchungszeilen.csv", "Buchungszeilen", "Einzelne Soll- und Habenzeilen der Buchungen",
        [numeric("ZEILE_ID", "Interne Kennung der Buchungszeile")],
        [
            numeric("BUCHUNG_ID", "Buchung"),
            numeric("KONTO_ID", "Konto"),
            text("KONTONUMMER", "Kontonummer"),
            numeric("PARTNER_ID", "Geschäftspartner"),
            text("BUCHUNGSTEXT", "Buchungstext der Zeile"),
            numeric("SOLL", "Soll in Hauswährung", 2),
            numeric("HABEN", "Haben in Hauswährung", 2),
            numeric("BETRAG_FREMDWAEHRUNG", "Betrag in Fremdwährung", 2),
            text("WAEHRUNG", "Währung der Zeile"),
            numeric("STEUER_ID", "Steuer"),
            numeric("STEUER_BEMESSUNGSGRUNDLAGE", "Bemessungsgrundlage der Steuer", 2),
            day("FAELLIG_AM", "Fälligkeitsdatum"),
        ],
        [
            ForeignKey(["BUCHUNG_ID"], "Buchungen"),
            ForeignKey(["KONTO_ID"], "Sachkonten"),
            ForeignKey(["PARTNER_ID"], "Geschaeftspartner"),
            ForeignKey(["STEUER_ID"], "Steuern"),
        ],
    )
    documents = Table(
        "belege.csv", "Belege", "Ausgangs- und Eingangsrechnungen, Gutschriften und Belastungen",
        [numeric("BELEG_ID", "Interne Kennung des Belegs")],
        [
            text("BELEGNUMMER", "Belegnummer"),
            text("BELEGART", "Belegart"),
            day("BELEGDATUM", "Belegdatum"),
            day("LEISTUNGSDATUM", "Leistungsdatum bzw. Beginn des Leistungszeitraums"),
            day("LEISTUNGSENDE", "Ende des Leistungszeitraums"),
            day("FAELLIG_AM", "Fälligkeitsdatum"),
            numeric("PARTNER_ID", "Geschäftspartner"),
            text("REFERENZ", "Referenz des Geschäftspartners"),
            text("URSPRUNGSBELEG", "Berichtigter Ursprungsbeleg"),
            text("STATUS", "Status (Posted = gebucht, Cancelled = storniert)"),
            text("WAEHRUNG", "Belegwährung"),
            numeric("WECHSELKURS", "Wechselkurs zur Hauswährung", 6),
            numeric("NETTO", "Nettobetrag in Belegwährung", 2),
            numeric("STEUER", "Steuerbetrag in Belegwährung", 2),
            numeric("BRUTTO", "Bruttobetrag in Belegwährung", 2),
            numeric("OFFEN", "Offener Betrag in Belegwährung", 2),
            numeric("BRUTTO_HAUSWAEHRUNG", "Bruttobetrag in Hauswährung", 2),
            numeric("BUCHUNG_ID", "Buchung des Belegs"),
        ],
        [
            ForeignKey(["PARTNER_ID"], "Geschaeftspartner"),
            ForeignKey(["BUCHUNG_ID"], "Buchungen"),
        ],
    )
    lines = Table(
        "belegpositionen.csv", "Belegpositionen", "Positionen der Belege",
        [numeric("POSITION_ID", "Interne Kennung der Position")],
        [
            numeric("BELEG_ID", "Beleg"),
            numeric("POSITION", "Positionsnummer"),
            text("ZEILENART", "Zeilenart (Product = Position, Section = Abschnitt, Note = Hinweis)"),
            text("ARTIKEL", "Artikel"),
            text("BESCHREIBUNG", "Beschreibung"),
            numeric("MENGE", "Menge", 4),
            text("EINHEIT", "Mengeneinheit"),
            numeric("EINZELPREIS", "Einzelpreis in Belegwährung", 6),
            numeric("RABATT_PROZENT", "Rabatt in Prozent", 2),
            numeric("KONTO_ID", "Erlös- bzw. Aufwandskonto"),
            numeric("NETTO", "Nettobetrag in Belegwährung", 2),
            numeric("BRUTTO", "Bruttobetrag in Belegwährung", 2),
        ],
        [
            ForeignKey(["BELEG_ID"], "Belege"),
            ForeignKey(["KONTO_ID"], "Sachkonten"),
        ],
    )
    line_taxes = Table(
        "belegpositionssteuern.csv", "Belegpositionssteuern", "Steuern je Belegposition",
        [numeric("POSITION_ID", "Position"), numeric("STEUER_ID", "Steuer")],
        [],
        [
            ForeignKey(["POSITION_ID"], "Belegpositionen"),
            ForeignKey(["STEUER_ID"], "Steuern"),
        ],
    )
    payments = Table(
        "zahlungen.csv", "Zahlungen", "Zahlungseingänge und Zahlungsausgänge",
        [numeric("ZAHLUNG_ID", "Interne Kennung der Zahlung")],
        [
            text("ZAHLUNGSNUMMER", "Zahlungsnummer"),
            day("ZAHLUNGSDATUM", "Zahlungsdatum"),
            text("RICHTUNG", "Richtung (Receive = Eingang, Send = Ausgang)"),
            text("PARTNERART", "Art des Geschäftspartners"),
            numeric("PARTNER_ID", "Geschäftspartner"),
            text("JOURNAL", "Journal"),
            numeric("BETRAG", "Betrag in Zahlungswährung", 2),
            text("WAEHRUNG", "Zahlungswährung"),
            numeric("WECHSELKURS", "Wechselkurs zur Hauswährung", 6),
            text("VERWENDUNGSZWECK", "Verwendungszweck"),
            text("STATUS", "Status (Posted = gebucht, Cancelled = storniert)"),
            numeric("BUCHUNG_ID", "Buchung der Zahlung"),
        ],
        [
            ForeignKey(["PARTNER_ID"], "Geschaeftspartner"),
            ForeignKey(["BUCHUNG_ID"], "Buchungen"),
        ],
    )
    matches = Table(
        "ausgleiche.csv", "Ausgleiche", "Ausgleich offener Posten (welche Sollzeile mit welcher Habenzeile)",
        [numeric("AUSGLEICH_ID", "Interne Kennung des Ausgleichs")],
        [
            numeric("SOLL_ZEILE_ID", "Ausgeglichene Sollzeile"),
            numeric("HABEN_ZEILE_ID", "Ausgeglichene Habenzeile"),
            numeric("BETRAG", "Ausgeglichener Betrag in Hauswährung", 2),
            day("DATUM", "Datum des Ausgleichs"),
        ],
        [
            ForeignKey(["SOLL_ZEILE_ID"], "Buchungszeilen", {"SOLL_ZEILE_ID": "ZEILE_ID"}),
            ForeignKey(["HABEN_ZEILE_ID"], "Buchungszeilen", {"HABEN_ZEILE_ID": "ZEILE_ID"}),
        ],
    )
    return {
        "accounts": accounts, "taxes": taxes, "partners": partners, "entries": entries,
        "items": items, "documents": documents, "lines": lines, "line_taxes": line_taxes,
        "payments": payments, "matches": matches,
    }


def _name(record):
    return record.name if record is not None else None


class TaxAuditExportWizard(Model):
    """The tax audit data export (GoBD Datenzugriff): one company's books for a period as
    the ZIP a German tax auditor imports."""

    _verbose_name = "Tax Audit Export"
    _transient = True

    company = ManyToOne(
        "Company",
        related_name="tax_audit_export_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: _last_year_start(),
        hint="The first day of the period the auditor asked for — usually the first day of a fiscal year.",
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: _last_year_end(),
        hint="The last day of the period the auditor asked for.",
    )

    @Model.client_callable
    async def action_download_export(self):
        content, filename = await self.export_zip()
        return {
            "type": "file_download",
            "filename": filename,
            "content": base64.b64encode(content).decode("ascii"),
            "mimetype": "application/zip",
        }

    async def export_zip(self):
        """`(zip bytes, file name)` for this company and period."""
        await self.fetch_related("company", "company__country")
        company = self.company
        if not company:
            raise UserError(t("Choose the company whose books to export."))
        if not (self.date_from and self.date_to) or self.date_from > self.date_to:
            raise UserError(t("The From Date must be on or before the To Date."))
        with as_company(company.id):
            tables = await self._collect(company)
        index = _gdpdu.index_xml(
            list(tables.values()),
            supplier_name=company.name,
            supplier_location=self._location(company),
            supplier_comment=(
                f"Datenträgerüberlassung nach § 147 Abs. 6 AO; Zeitraum "
                f"{_gdpdu.format_date(self.date_from)} bis {_gdpdu.format_date(self.date_to)}"
            ),
            media_name="Datenträger 1",
            valid_from=self.date_from,
            valid_to=self.date_to,
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("index.xml", index)
            with open(_DTD_PATH, "rb") as dtd:
                archive.writestr(_gdpdu.DTD_NAME, dtd.read())
            for table in tables.values():
                archive.writestr(table.url, table.csv())
        slug = re.sub(r"[^A-Za-z0-9]+", "_", company.name or "").strip("_") or str(company.id)
        filename = f"Datenzugriff_{slug}_{self.date_from:%Y%m%d}-{self.date_to:%Y%m%d}.zip"
        return buffer.getvalue(), filename

    def _location(self, company):
        place = " ".join(part for part in (company.zip, company.city) if part)
        country = company.country.iso_alpha_2() if company.country else ""
        return ", ".join(part for part in (company.street, place, country) if part) or company.name

    async def _collect(self, company):
        """Fill every table from the company's books for the period. Runs inside
        `as_company(company)`."""
        tables = _tables()
        period = Q(date__gte=self.date_from) & Q(date__lte=self.date_to)
        account_ids, partner_ids, tax_ids = set(), set(), set()

        # Journal entries and their items -------------------------------------------------
        entries = await get_model("JournalEntry").filter(
            Q(company=company.id) & Q(state__in=_BOOKED) & period
        ).order_by("date ASC", "number ASC", "id ASC").prefetch_related(
            "journal", "company_currency", "created_by",
        ).all()
        entry_ids = [entry.id for entry in entries]
        for entry in entries:
            created = entry.created_date
            tables["entries"].add(
                BUCHUNG_ID=entry.id,
                BUCHUNGSNUMMER=entry.number,
                BUCHUNGSDATUM=entry.date,
                JOURNAL=_name(entry.journal),
                JOURNALART=entry.journal.type if entry.journal else None,
                REFERENZ=entry.reference,
                BUCHUNGSTEXT=entry.narration,
                STATUS=entry.state,
                STORNIERT_MIT=entry.cancelled_with,
                SOLL_SUMME=entry.total_debit,
                HABEN_SUMME=entry.total_credit,
                HAUSWAEHRUNG=_name(entry.company_currency),
                ERFASST_AM=created,
                ERFASST_UM=created.strftime("%H:%M:%S") if created else None,
                ERFASST_VON=_name(entry.created_by),
            )
        items = []
        if entry_ids:
            items = await get_model("JournalEntryLine").filter(entry__in=entry_ids).order_by(
                "entry ASC", "id ASC"
            ).prefetch_related("account", "currency").all()
        line_ids = []
        for item in items:
            line_ids.append(item.id)
            account_ids.add(item.account_id)
            partner_ids.add(item.contact_id)
            tax_ids.add(item.tax_id)
            tables["items"].add(
                ZEILE_ID=item.id,
                BUCHUNG_ID=item.entry_id,
                KONTO_ID=item.account_id,
                KONTONUMMER=None,  # filled from the company's chart below
                PARTNER_ID=item.contact_id,
                BUCHUNGSTEXT=item.label,
                SOLL=item.debit,
                HABEN=item.credit,
                BETRAG_FREMDWAEHRUNG=item.amount_currency if item.currency else None,
                WAEHRUNG=_name(item.currency),
                STEUER_ID=item.tax_id,
                STEUER_BEMESSUNGSGRUNDLAGE=item.tax_base if item.tax_id else None,
                FAELLIG_AM=item.due_date,
            )

        # Documents and their lines -------------------------------------------------------
        documents = await get_model("FinancialDocument").filter(
            Q(company=company.id) & Q(state__in=_BOOKED) & Q(number__isnull=False) & period
        ).order_by("date ASC", "number ASC", "id ASC").prefetch_related("currency").all()
        for document in documents:
            partner_ids.add(document.contact_id)
            tables["documents"].add(
                BELEG_ID=document.id,
                BELEGNUMMER=document.number,
                BELEGART=document.type,
                BELEGDATUM=document.date,
                LEISTUNGSDATUM=document.supply_date,
                LEISTUNGSENDE=document.supply_end_date,
                FAELLIG_AM=document.due_date,
                PARTNER_ID=document.contact_id,
                REFERENZ=document.reference,
                URSPRUNGSBELEG=document.source_document,
                STATUS=document.state,
                WAEHRUNG=_name(document.currency),
                WECHSELKURS=document.exchange_rate,
                NETTO=document.subtotal,
                STEUER=document.total_tax,
                BRUTTO=document.total_amount,
                OFFEN=document.total_due,
                BRUTTO_HAUSWAEHRUNG=document.amount_company_currency,
                BUCHUNG_ID=document.entry_id,
            )
        document_ids = [document.id for document in documents]
        lines = []
        if document_ids:
            lines = await get_model("FinancialDocumentLine").filter(
                financial_document__in=document_ids
            ).order_by("financial_document ASC", "sequence ASC", "id ASC").prefetch_related(
                "product", "uom", "taxes",
            ).all()
        position = {}
        for line in lines:
            position[line.financial_document_id] = position.get(line.financial_document_id, 0) + 1
            account_ids.add(line.account_id)
            tables["lines"].add(
                POSITION_ID=line.id,
                BELEG_ID=line.financial_document_id,
                POSITION=position[line.financial_document_id],
                ZEILENART=line.display_type,
                ARTIKEL=_name(line.product),
                BESCHREIBUNG=line.description,
                MENGE=line.quantity if line.display_type == "Product" else None,
                EINHEIT=_name(line.uom),
                EINZELPREIS=line.unit_price if line.display_type == "Product" else None,
                RABATT_PROZENT=line.discount if line.display_type == "Product" else None,
                KONTO_ID=line.account_id,
                NETTO=line.subtotal if line.display_type == "Product" else None,
                BRUTTO=line.total if line.display_type == "Product" else None,
            )
            for tax in line.taxes or []:
                tax_ids.add(tax.id)
                tables["line_taxes"].add(POSITION_ID=line.id, STEUER_ID=tax.id)

        # Payments ------------------------------------------------------------------------
        payments = await get_model("Payment").filter(
            Q(company=company.id) & Q(state__in=_BOOKED) & Q(number__isnull=False) & period
        ).order_by("date ASC", "number ASC", "id ASC").prefetch_related("journal", "currency").all()
        for payment in payments:
            partner_ids.add(payment.contact_id)
            tables["payments"].add(
                ZAHLUNG_ID=payment.id,
                ZAHLUNGSNUMMER=payment.number,
                ZAHLUNGSDATUM=payment.date,
                RICHTUNG=payment.type,
                PARTNERART=payment.partner_type,
                PARTNER_ID=payment.contact_id,
                JOURNAL=_name(payment.journal),
                BETRAG=payment.total_amount,
                WAEHRUNG=_name(payment.currency),
                WECHSELKURS=payment.exchange_rate,
                VERWENDUNGSZWECK=payment.memo,
                STATUS=payment.state,
                BUCHUNG_ID=payment.entry_id,
            )

        # Open-item matching of the exported items ---------------------------------------
        if line_ids:
            matches = await get_model("Reconciliation").filter(
                Q(debit_line__in=line_ids) | Q(credit_line__in=line_ids)
            ).order_by("id ASC").all()
            for match in matches:
                tables["matches"].add(
                    AUSGLEICH_ID=match.id,
                    SOLL_ZEILE_ID=match.debit_line_id,
                    HABEN_ZEILE_ID=match.credit_line_id,
                    BETRAG=match.amount,
                    DATUM=match.date,
                )

        # Master data the books name ------------------------------------------------------
        await self._add_accounts(tables, company, account_ids)
        await self._add_taxes(tables, tax_ids)
        await self._add_partners(tables, partner_ids)
        return tables

    async def _add_accounts(self, tables, company, account_ids):
        """The company's chart — every account it adopted, plus any the books name (archived
        ones included: the books name them) — under
        the company's OWN account numbers (`display_code`, resolved for the company being
        acted for: a shared account carries each company's national number)."""
        Account = get_model("Account")
        accounts = await Account.filter(
            Q(companies__id=company.id) | Q(id__in=[i for i in account_ids if i] or [0])
        ).include_archived().order_by("id ASC").all()
        codes = {}
        for account in accounts:
            codes[account.id] = account.display_code
            tables["accounts"].add(
                KONTO_ID=account.id,
                KONTONUMMER=account.display_code,
                BEZEICHNUNG=account.display_name,
                KONTOART=account.type,
                ABSTIMMBAR=account.reconcile,
            )
        for row in tables["items"].rows:
            row["KONTONUMMER"] = codes.get(row["KONTO_ID"])

    async def _add_taxes(self, tables, tax_ids):
        ids = [i for i in tax_ids if i]
        if not ids:
            return
        for tax in await get_model("Tax").filter(id__in=ids).include_archived().order_by("id ASC").all():
            tables["taxes"].add(
                STEUER_ID=tax.id,
                BEZEICHNUNG=tax.name,
                STEUERSATZ=tax.rate,
                BERECHNUNG=tax.computation_method,
                ANWENDUNG=tax.applies_on,
                STEUERKATEGORIE=tax.vat_category,
                BEFREIUNGSGRUND=tax.exemption_reason,
                BEFREIUNGSCODE=tax.exemption_reason_code,
            )

    async def _add_partners(self, tables, partner_ids):
        ids = [i for i in partner_ids if i]
        if not ids:
            return
        contacts = await get_model("Contact").filter(id__in=ids).include_archived().order_by("id ASC").prefetch_related(
            "country"
        ).all()
        for contact in contacts:
            tables["partners"].add(
                PARTNER_ID=contact.id,
                NAME=contact.name,
                STRASSE=contact.street,
                ADRESSZUSATZ=contact.street2,
                PLZ=contact.zip,
                ORT=contact.city,
                LAND=contact.country.iso_alpha_2() if contact.country else None,
                UST_IDNR=contact.tax_number,
                KUNDE=contact.is_customer,
                LIEFERANT=contact.is_vendor,
                EMAIL=contact.email,
                TELEFON=contact.phone,
            )
