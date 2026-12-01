# SPDX-License-Identifier: Apache-2.0
"""GoBD: posted bookings stay as booked, and the tax audit data export (Datenzugriff, § 147
Abs. 6 AO) in the GDPdU description standard.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_de -k test_gobd
"""

import base64
import io
import os
import zipfile
from datetime import date, timedelta

from lxml import etree

import fullfinity
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.view_gate import compose_forms_for_models
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _nodes(item)

_DTD = os.path.join(os.path.dirname(os.path.dirname(__file__)), "gdpdu", "gdpdu-01-09-2004.dtd")


def _validating_dtd():
    """The official DTD, made deterministic for a validating parser. Its `Media` model
    (`Name, Command*, Table*, Command*, …`) is ambiguous, which libxml2 refuses to load at
    all; the file shipped in the export is the official one, unchanged."""
    with open(_DTD, encoding="utf-8") as f:
        text = f.read()
    official = "<!ELEMENT Media (Name, Command*, Table*, Command*, AcceptNoTables?)>"
    assert official in text
    text = text.replace(official, "<!ELEMENT Media (Name, Command*, Table*, AcceptNoTables?)>")
    text = text.split("?>", 1)[1]  # an external DTD carries no XML declaration for lxml
    return etree.DTD(io.StringIO(text))


class GobdTestBase(InvoicingGapsTestBase):
    async def setUp(self):
        await super().setUp()
        de = await get_model("Module").filter(identifier="l10n_de").first()
        await get_model("CompanyConfig").set_value("fiscal_localization", de.id, self.company_a.id)

    async def _manual_entry(self, company_journal=None, amount=50.0):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = (await JournalEntry.create(
            date=date.today(), journal=(company_journal or self.bank_journal).id, state="Draft",
            reference="Umbuchung",
        ))[0]
        await JournalEntryLine.create(entry=entry, account=self.bank_account, debit=amount, credit=0.0, label="a")
        await JournalEntryLine.create(entry=entry, account=self.expense_account, debit=0.0, credit=amount, label="b")
        await entry.post()
        return await JournalEntry.filter(id=entry.id).first()


class TestPostedBookingsStayAsBooked(GobdTestBase):
    async def test_a_cancelled_invoice_cannot_be_reopened(self):
        invoice = await self._create_posted_invoice(amount=200.0)
        await invoice.cancel()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        with self.assertRaises(UserError) as caught:
            await invoice.reset()
        self.assertIn(invoice.number, str(caught.exception))
        self.assertIn("credit note", str(caught.exception))
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.state, "Cancelled")

    async def test_a_cancelled_entry_cannot_be_reopened(self):
        entry = await self._manual_entry()
        await entry.action_cancel()
        entry = await get_model("JournalEntry").filter(id=entry.id).first()
        with self.assertRaises(UserError) as caught:
            await entry.action_reset_to_draft()
        self.assertIn("correcting entry", str(caught.exception))
        self.assertEqual((await get_model("JournalEntry").filter(id=entry.id).first()).state, "Cancelled")

    async def test_a_cancelled_payment_cannot_be_reopened(self):
        invoice = await self._create_posted_invoice(amount=120.0)
        await self._pay_invoice_full(invoice)
        payment = await get_model("Payment").filter(company=self.company_a.id, state="Posted").order_by("id DESC").first()
        await payment.cancel()
        payment = await get_model("Payment").filter(id=payment.id).first()
        with self.assertRaises(UserError) as caught:
            await payment.reset()
        self.assertIn("new payment", str(caught.exception))

    async def test_a_company_not_keeping_german_books_keeps_reset(self):
        """The rule follows the company's accounting localization: elsewhere a cancelled
        invoice may still be reopened."""
        invoice = await self._create_posted_invoice(
            amount=80.0, company=self.company_b, journal=self.sale_journal_b,
        )
        await invoice.cancel()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        await invoice.reset()
        self.assertEqual((await get_model("FinancialDocument").filter(id=invoice.id).first()).state, "Draft")


class TestResetIsNotOffered(GobdTestBase):
    """The Reset button is not offered where pressing it could only refuse: `reopenable`
    answers per record — for a whole page in one go — and the three forms read it."""

    async def test_a_posted_record_of_german_books_is_not_reopenable(self):
        german = await self._create_posted_invoice(amount=200.0)
        await german.cancel()
        elsewhere = await self._create_posted_invoice(amount=80.0, company=self.company_b, journal=self.sale_journal_b)
        await elsewhere.cancel()
        FinancialDocument = get_model("FinancialDocument")
        page = {doc.id: doc.reopenable for doc in await FinancialDocument.filter(id__in=[german.id, elsewhere.id]).all()}
        self.assertEqual(page, {german.id: False, elsewhere.id: True})

        entry = await self._manual_entry()
        await entry.action_cancel()
        self.assertFalse((await get_model("JournalEntry").filter(id=entry.id).first()).reopenable)

        invoice = await self._create_posted_invoice(amount=120.0)
        await self._pay_invoice_full(invoice)
        payment = await get_model("Payment").filter(company=self.company_a.id, state="Posted").order_by("id DESC").first()
        await payment.cancel()
        self.assertFalse((await get_model("Payment").filter(id=payment.id).first()).reopenable)

    async def test_the_reset_buttons_read_it(self):
        forms = compose_forms_for_models(REPO_ROOT, ["FinancialDocument", "Payment", "JournalEntry"])
        for model, view, anchor in (
            ("FinancialDocument", "financial_document_form_view", "reset"),
            ("Payment", "payment_form_view", "reset"),
            ("JournalEntry", "journal_entry_form_view", "reset_to_draft"),
        ):
            arch = forms[model][view]
            button = next(node for node in _nodes(arch) if node.get("anchor") == anchor)
            self.assertIn("Q(reopenable=True)", button["properties"]["visible"], model)
            self.assertIn("Q(state='Cancelled')", button["properties"]["visible"], model)
            # Read by the rule, so it must be on the form (hidden).
            field = next(node for node in _nodes(arch) if node.get("type") == "field" and node.get("name") == "reopenable")
            self.assertFalse(field["properties"]["visible"], model)


class TestTaxAuditExport(GobdTestBase):
    async def _export(self, company=None, date_from=None, date_to=None):
        wizard = await get_model("TaxAuditExportWizard").new({
            "company": (company or self.company_a).id,
            "date_from": date_from or date.today() - timedelta(days=1),
            "date_to": date_to or date.today() + timedelta(days=1),
        })
        action = await wizard.action_download_export()
        self.assertEqual(action["type"], "file_download")
        self.assertEqual(action["mimetype"], "application/zip")
        self.assertTrue(action["filename"].startswith("Datenzugriff_") and action["filename"].endswith(".zip"))
        return zipfile.ZipFile(io.BytesIO(base64.b64decode(action["content"])))

    @staticmethod
    def _rows(archive, url):
        """The CSV as lists of raw (unquoted) cells, header first."""
        lines = archive.read(url).decode("utf-8").split("\r\n")
        assert lines[-1] == ""
        rows = []
        for line in lines[:-1]:
            cells, cell, quoted, i = [], "", False, 0
            while i < len(line):
                ch = line[i]
                if quoted:
                    if ch == '"' and line[i + 1:i + 2] == '"':
                        cell += '"'
                        i += 1
                    elif ch == '"':
                        quoted = False
                    else:
                        cell += ch
                elif ch == '"':
                    quoted = True
                elif ch == ";":
                    cells.append(cell)
                    cell = ""
                else:
                    cell += ch
                i += 1
            cells.append(cell)
            rows.append(cells)
        return rows

    def _table(self, archive, url):
        header, *data = self._rows(archive, url)
        return [dict(zip(header, row)) for row in data]

    async def test_the_index_is_valid_against_the_official_dtd_and_describes_every_file(self):
        await self._create_posted_invoice(amount=300.0)
        archive = await self._export()
        names = set(archive.namelist())
        self.assertIn("index.xml", names)
        self.assertIn("gdpdu-01-09-2004.dtd", names)
        # The DTD handed over is the official one, byte for byte.
        with open(_DTD, "rb") as f:
            self.assertEqual(archive.read("gdpdu-01-09-2004.dtd"), f.read())

        raw = archive.read("index.xml")
        self.assertIn(b'<!DOCTYPE DataSet SYSTEM "gdpdu-01-09-2004.dtd">', raw)
        root = etree.fromstring(raw)
        dtd = _validating_dtd()
        self.assertTrue(dtd.validate(root), dtd.error_log.filter_from_errors())

        tables = root.findall("Media/Table")
        urls = {t.findtext("URL") for t in tables}
        self.assertEqual(urls, names - {"index.xml", "gdpdu-01-09-2004.dtd"})
        self.assertEqual(
            {t.findtext("Name") for t in tables},
            {"Sachkonten", "Steuern", "Geschaeftspartner", "Buchungen", "Buchungszeilen", "Belege",
             "Belegpositionen", "Belegpositionssteuern", "Zahlungen", "Ausgleiche"},
        )
        table_names = {t.findtext("Name") for t in tables}
        for table in tables:
            layout = table.find("VariableLength")
            self.assertEqual(table.findtext("DecimalSymbol"), ",")
            self.assertIsNotNone(table.find("UTF8"))
            self.assertEqual(layout.findtext("RecordDelimiter"), "\r\n")
            declared = [c.findtext("Name") for c in layout if c.tag in ("VariablePrimaryKey", "VariableColumn")]
            # Every file states the declared columns, in the declared order.
            header, *data = self._rows(archive, table.findtext("URL"))
            self.assertEqual(header, declared, table.findtext("URL"))
            for row in data:
                self.assertEqual(len(row), len(declared), (table.findtext("URL"), row))
            # Every foreign key names a table of this export, and its columns exist.
            for fk in layout.findall("ForeignKey"):
                self.assertIn(fk.findtext("References"), table_names)
                for name in fk.findall("Name"):
                    self.assertIn(name.text, declared)

    async def test_the_books_of_the_period_are_complete_and_balanced(self):
        invoice = await self._create_posted_invoice(amount=1000.0)
        await self._pay_invoice_full(invoice)
        manual = await self._manual_entry(amount=12.5)
        cancelled = await self._create_posted_invoice(amount=40.0)
        await cancelled.cancel()
        archive = await self._export()

        documents = {row["BELEGNUMMER"]: row for row in self._table(archive, "belege.csv")}
        self.assertIn(invoice.number, documents)
        row = documents[invoice.number]
        self.assertEqual(row["BELEGART"], "Customer Invoice")
        self.assertEqual(row["BELEGDATUM"], date.today().strftime("%d.%m.%Y"))
        self.assertEqual(row["NETTO"], "1000,00")
        self.assertEqual(row["STEUER"], "100,00")
        self.assertEqual(row["BRUTTO"], "1100,00")
        self.assertEqual(row["STATUS"], "Posted")
        # A cancellation stays on file — flagged, never dropped.
        self.assertEqual(documents[cancelled.number]["STATUS"], "Cancelled")

        entries = {row["BUCHUNG_ID"]: row for row in self._table(archive, "buchungen.csv")}
        self.assertIn(str(manual.id), entries)
        self.assertEqual(entries[str(manual.id)]["BUCHUNGSNUMMER"], manual.number)
        self.assertTrue(entries[str(manual.id)]["ERFASST_AM"])
        self.assertEqual(entries[row["BUCHUNG_ID"]]["STATUS"], "Posted")

        items = self._table(archive, "buchungszeilen.csv")
        self.assertTrue(all(i["BUCHUNG_ID"] in entries for i in items))
        posted = {k for k, v in entries.items() if v["STATUS"] == "Posted"}

        def total(column):
            return round(sum(float(i[column].replace(",", ".") or 0) for i in items if i["BUCHUNG_ID"] in posted), 2)

        self.assertEqual(total("SOLL"), total("HABEN"))

        payments = self._table(archive, "zahlungen.csv")
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0]["BETRAG"], "1100,00")
        self.assertEqual(payments[0]["RICHTUNG"], "Receive")
        # The payment settled the invoice: the match is exported between the two items.
        matches = self._table(archive, "ausgleiche.csv")
        item_ids = {i["ZEILE_ID"] for i in items}
        self.assertTrue(matches)
        for match in matches:
            self.assertIn(match["SOLL_ZEILE_ID"], item_ids)
            self.assertIn(match["HABEN_ZEILE_ID"], item_ids)

        lines = self._table(archive, "belegpositionen.csv")
        line_taxes = self._table(archive, "belegpositionssteuern.csv")
        taxes = {row["STEUER_ID"]: row for row in self._table(archive, "steuern.csv")}
        ours = [line for line in lines if line["BELEG_ID"] == str(invoice.id)]
        self.assertEqual([(l["MENGE"], l["EINZELPREIS"], l["NETTO"]) for l in ours], [("1,0000", "1000,000000", "1000,00")])
        tax_link = [lt for lt in line_taxes if lt["POSITION_ID"] == ours[0]["POSITION_ID"]]
        self.assertEqual(taxes[tax_link[0]["STEUER_ID"]]["STEUERSATZ"], "10,0000")

        partners = {row["PARTNER_ID"]: row for row in self._table(archive, "geschaeftspartner.csv")}
        self.assertEqual(partners[str(self.customer.id)]["NAME"], "Gaps Customer")
        self.assertEqual(partners[str(self.customer.id)]["KUNDE"], "J")

    async def test_accounts_carry_the_companys_own_numbers(self):
        """A chart account is shared; each company numbers it its own way. The export states
        the exporting company's number — on the chart and on every booking line."""
        Fk = get_model("FkAccountCompany")
        overlay = await Fk.filter(account=self.income_account.id, company=self.company_a.id).first()
        if overlay:
            await overlay.update(code="8400", name="Erlöse 19 % USt")
        else:
            await Fk.create(account=self.income_account.id, company=self.company_a.id, code="8400", name="Erlöse 19 % USt")
        await self._create_posted_invoice(amount=10.0)
        archive = await self._export()
        accounts = {row["KONTO_ID"]: row for row in self._table(archive, "sachkonten.csv")}
        self.assertEqual(accounts[str(self.income_account.id)]["KONTONUMMER"], "8400")
        self.assertEqual(accounts[str(self.income_account.id)]["BEZEICHNUNG"], "Erlöse 19 % USt")
        income_items = [
            i for i in self._table(archive, "buchungszeilen.csv") if i["KONTO_ID"] == str(self.income_account.id)
        ]
        self.assertTrue(income_items)
        self.assertEqual({i["KONTONUMMER"] for i in income_items}, {"8400"})

    async def test_only_the_chosen_company_and_period(self):
        ours = await self._create_posted_invoice(amount=10.0)
        theirs = await self._create_posted_invoice(amount=20.0, company=self.company_b, journal=self.sale_journal_b)
        draft = (await get_model("FinancialDocument").create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date.today(),
        ))[0]
        archive = await self._export()
        ids = {row["BELEG_ID"] for row in self._table(archive, "belege.csv")}
        self.assertIn(str(ours.id), ids)
        self.assertNotIn(str(theirs.id), ids)
        self.assertNotIn(str(draft.id), ids)
        entry_ids = {row["BUCHUNG_ID"] for row in self._table(archive, "buchungen.csv")}
        self.assertNotIn(str(theirs.entry_id), entry_ids)

        # A period that ended before today holds none of it.
        earlier = await self._export(date_from=date(2000, 1, 1), date_to=date(2000, 12, 31))
        self.assertEqual(self._table(earlier, "belege.csv"), [])
        root = etree.fromstring(earlier.read("index.xml"))
        self.assertEqual(root.findtext("Media/Table/Validity/Range/From"), "01.01.2000")
        self.assertEqual(root.findtext("Media/Table/Validity/Range/To"), "31.12.2000")

    async def test_a_period_must_run_forwards(self):
        wizard = await get_model("TaxAuditExportWizard").new({
            "company": self.company_a.id, "date_from": date(2026, 2, 1), "date_to": date(2026, 1, 1),
        })
        with self.assertRaises(UserError):
            await wizard.action_download_export()

    async def test_text_values_cannot_break_a_record(self):
        """A quote is doubled and a line break becomes a space, so a narration with either
        stays one field of one record."""
        entry = await self._manual_entry()
        # Narration is frozen once posted — set it on a fresh draft, then post.
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        draft = (await JournalEntry.create(
            date=date.today(), journal=self.bank_journal.id, state="Draft",
            narration='Zeile 1\r\nZeile "2"; Ende',
        ))[0]
        await JournalEntryLine.create(entry=draft, account=self.bank_account, debit=5.0, credit=0.0, label="x")
        await JournalEntryLine.create(entry=draft, account=self.expense_account, debit=0.0, credit=5.0, label="y")
        await draft.post()
        archive = await self._export()
        raw = archive.read("buchungen.csv").decode("utf-8")
        self.assertIn('"Zeile 1 Zeile ""2""; Ende"', raw)
        rows = {row["BUCHUNG_ID"]: row for row in self._table(archive, "buchungen.csv")}
        self.assertEqual(rows[str(draft.id)]["BUCHUNGSTEXT"], 'Zeile 1 Zeile "2"; Ende')
        self.assertIn(str(entry.id), rows)
