# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The DATEV export, byte for byte, from a German company's month of ordinary postings.

A Berlin company keeps its books in SKR 03 and trades for a month: a domestic invoice at
19 % (to 8400, DATEV's automatic "Erlöse 19 % USt") and 7 % (to the plain 8200), a
supply to an Austrian business (to the automatic 8125), a domestic bill, a service bought
from a Dutch business under § 13b, an invoice in US dollars to a customer abroad, an
untaxed sale to the automatic 8400, and the customer paying the first invoice.

Each must reach DATEV as its import expects (DATEV-Format EXTF 700, Buchungsstapel 13):
gross amounts and tax keys, the VAT lines folded in; a key beside a plain account and
none beside an automatic one (40 when an automatic account takes no VAT); customers and
vendors on their personal accounts; the payment citing the invoice's number so DATEV
clears the open item; the dollar invoice in dollars with its rate and its euro amount;
the VAT id on the intra-EU supply. And the files are Windows-1252 with a decimal comma.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_de_datev
"""

import base64
import io
import os
import re
import zipfile
from datetime import date, timedelta

import yaml

from fullfinity.engine.base import UserError, as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


def _fields(line: str) -> list:
    return line.split(";")


class DatevExportTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.de = await Country.filter(code="DEU").first()
        self.at = await Country.filter(code="AUT").first()
        self.nl = await Country.filter(code="NLD").first()
        self.us = await Country.filter(code="USA").first()
        Currency = get_model("Currency")
        self.eur = await Currency.filter(name="EUR").include_archived().first()
        self.usd = await Currency.filter(name="USD").include_archived().first()
        if not self.usd.active:
            await self.usd.update(active=True)
        self.company = (await get_model("Company").create(
            name="Spreeblick Handel GmbH", currency=self.eur.id, country=self.de.id,
            tax_number="DE811907980", legal_form="GmbH",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_de").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        CompanyConfig = get_model("CompanyConfig")
        for key, value in (
            ("datev_consultant_number", 29098), ("datev_client_number", 55003),
            ("datev_chart", "SKR 03"), ("datev_account_length", 4), ("datev_lock_postings", False),
        ):
            await CompanyConfig.set_value(key, value, self.company.id)

        Tax = get_model("Tax")
        self.taxes = {tax.identifier: tax for tax in await Tax.filter(identifier__startswith="de_").all()}

        # The company's own SKR 03 accounts, by the number DATEV gives them.
        wanted = {"8400", "8200", "8125", "4930", "4900", "4980"}
        with as_company(self.company.id):
            chart = await get_model("Account").filter(companies__in=[self.company.id]).all()
        self.accounts = {account.display_code: account for account in chart if account.display_code in wanted}
        self.assertEqual(sorted(self.accounts), sorted(wanted))

        Contact = get_model("Contact")

        async def contact(name, country, vat=None, **extra):
            return (await Contact.create(
                name=name, country=country.id, tax_number=vat, is_customer=True, is_vendor=True, **extra,
            ))[0]

        self.mueller = await contact("Müller GmbH", self.de, "DE129273398", street="Torstraße 12",
                                     zip="10119", city="Berlin", email="buchhaltung@mueller.example")
        self.wien = await contact("Wiener Handel GmbH", self.at, "ATU12345678")
        self.schmidt = await contact("Bürobedarf Schmidt KG", self.de)
        self.dutch = await contact("Dutch Consulting BV", self.nl, "NL123456789B01")
        self.acme = await contact("Acme Corp", self.us)
        self.today = date.today()

    async def _document(self, contact, lines, doc_type="Customer Invoice", currency=None, exchange_rate=None,
                        **extra):
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(
            self.company.id, "Purchase" if doc_type == "Vendor Bill" else "Sale"
        )
        vals = {
            "type": doc_type, "contact": contact.id, "company": self.company.id, "journal": journal.id,
            "currency": (currency or self.eur).id, "date": self.today, "due_date": self.today + timedelta(days=14),
        }
        if exchange_rate:
            vals["exchange_rate"] = exchange_rate
        vals.update(extra)
        commands = []
        for description, amount, account, tax, *customs in lines:
            line = {
                "description": description, "quantity": 1.0, "unit_price": amount,
                "account": self.accounts[account].id,
                "taxes": [["set", [self.taxes[tax].id]]] if tax else [["clear"]],
            }
            if customs:
                line["customs_value"] = customs[0]
            commands.append(["create", line])
        with as_company(self.company.id):
            document = (await FinancialDocument.create(**vals))[0]
            await document.update(lines=commands)
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return await FinancialDocument.filter(id=document.id).first()

    async def _pay(self, document):
        journal = await get_model("Journal").resolve_default(self.company.id, "Bank")
        with as_company(self.company.id):
            wizard = await get_model("RecordPaymentWizard").new({
                "financial_document": document.id, "amount": document.total_due, "date": self.today,
                "journal": journal.id, "currency": self.eur.id, "invoice_number": document.number,
                "amount_due": document.total_due, "invoice_total": document.total_amount,
            })
            await wizard.action_confirm()
        return journal

    async def _wizard(self, **flags):
        return await get_model("DatevExportWizard").new({
            "company": self.company.id, "date_from": self.today.replace(day=1), "date_to": self.today,
            **flags,
        })

    async def _files(self, **flags):
        wizard = await self._wizard(**flags)
        with as_company(self.company.id):
            return await wizard.datev_files()

    def _bookings(self, files) -> list:
        content = next(data for name, data in files.items() if name.startswith("EXTF_Buchungsstapel_"))
        return content.decode("cp1252").split("\r\n")

    async def _month(self):
        self.domestic = await self._document(self.mueller, [
            ("Ware 19 %", 1000.0, "8400", "de_mwst_19"),
            ("Buch 7 %", 200.0, "8200", "de_mwst_7"),
        ])
        self.eu_supply = await self._document(self.wien, [("Lieferung AT", 500.0, "8125", "de_mwst_ig_lieferung")])
        self.bill = await self._document(self.schmidt, [("Papier", 300.0, "4930", "de_input_mwst_19")],
                                         doc_type="Vendor Bill")
        self.reverse_charge = await self._document(self.dutch, [("Beratung", 1000.0, "4900", "de_input_13b_eu_19")],
                                                   doc_type="Vendor Bill")
        self.dollars = await self._document(self.acme, [("Consulting", 1000.0, "8200", "de_mwst_nicht_steuerbar")],
                                            currency=self.usd, exchange_rate=0.9)
        self.untaxed = await self._document(self.mueller, [("Spende", 50.0, "8400", None)])
        self.bank_journal = await self._pay(self.domestic)

    @staticmethod
    def _by(records, contra, document):
        found = [r for r in records if r[7] == contra and r[10] == f'"{document}"']
        assert len(found) == 1, (contra, document, records)
        return found[0]

    async def test_the_month_reaches_datev_as_it_expects(self):
        await self._month()
        files = await self._files()
        self.assertEqual(sorted(name.split("_2")[0] for name in files), [
            "EXTF_Buchungsstapel", "EXTF_Debitoren_Kreditoren", "EXTF_Kontenbeschriftungen",
        ])
        lines = self._bookings(files)
        self.assertEqual(lines[-1], "", "every line, the last included, ends in CRLF")
        header = _fields(lines[0])
        self.assertEqual(len(header), 31)
        first = self.today.replace(day=1)
        self.assertEqual(header[:5], ['"EXTF"', "700", "21", '"Buchungsstapel"', "13"])
        self.assertTrue(re.fullmatch(r"\d{17}", header[5]), header[5])
        self.assertEqual(header[6:8], ["", '"FF"'])
        self.assertEqual(header[9:], [
            "", "29098", "55003", f"{self.today.year}0101", "4", f"{first:%Y%m%d}", f"{self.today:%Y%m%d}",
            f'"Buchungen {first:%m/%Y}"' if self.today == (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            else f'"Buchungen {first:%d.%m.}-{self.today:%d.%m.%Y}"',
            "", "1", "0", "0", '"EUR"', "", "", "", "", '"03"', "", "", "", "",
        ])
        columns = _fields(lines[1])
        self.assertEqual(len(columns), 125)
        self.assertEqual(columns[:11], [
            "Umsatz (ohne Soll/Haben-Kz)", "Soll/Haben-Kennzeichen", "WKZ Umsatz", "Kurs", "Basis-Umsatz",
            "WKZ Basis-Umsatz", "Konto", "Gegenkonto (ohne BU-Schlüssel)", "BU-Schlüssel", "Belegdatum",
            "Belegfeld 1",
        ])
        self.assertEqual(columns[113], "Festschreibung")
        records = [_fields(line) for line in lines[2:-1]]
        self.assertTrue(all(len(record) == 125 for record in records))

        personal = {
            row.contact_id: row.number
            for row in await get_model("DatevPersonalAccount").filter(company=self.company.id).all()
            if row.kind == ("Customer" if row.contact_id in (self.mueller.id, self.wien.id, self.acme.id) else "Vendor")
        }
        self.assertEqual(personal[self.mueller.id], 10000)
        self.assertEqual(sorted(personal[c.id] for c in (self.wien, self.acme)), [10001, 10002])
        self.assertEqual(sorted(personal[c.id] for c in (self.schmidt, self.dutch)), [70000, 70001])
        ddmm = f"{self.today:%d%m}"

        # 19 % to the automatic 8400: the gross, no key. 7 % to a plain account: key 2.
        r = self._by(records, "8400", self.domestic.number)
        self.assertEqual(r[:11], ["1190,00", '"S"', "", "", "", "", "10000", "8400", "", ddmm, f'"{self.domestic.number}"'])
        self.assertEqual(r[13], '"Müller GmbH"')
        self.assertEqual(r[113], "0")
        r = self._by(records, "8200", self.domestic.number)
        self.assertEqual(r[:9], ["214,00", '"S"', "", "", "", "", "10000", "8200", '"2"'])

        # Intra-EU supply to the automatic 8125: no key, and the customer's VAT id for the ZM.
        r = self._by(records, "8125", self.eu_supply.number)
        self.assertEqual(r[:9], ["500,00", '"S"', "", "", "", "", str(personal[self.wien.id]), "8125", ""])
        self.assertEqual(r[39], '"ATU12345678"')

        # A bill: the expense is the taxed side, so the vendor is the account, on Haben, key 9.
        r = self._by(records, "4930", self.bill.number)
        self.assertEqual(r[:9], ["357,00", '"H"', "", "", "", "", str(personal[self.schmidt.id]), "4930", '"9"'])

        # § 13b: the self-assessed VAT nets to nothing — the net under key 506 (DATEV books both).
        r = self._by(records, "4900", self.reverse_charge.number)
        self.assertEqual(r[:9], ["1000,00", '"H"', "", "", "", "", str(personal[self.dutch.id]), "4900", '"506"'])
        self.assertEqual(r[39], "", "§ 13b EU services carry no EU information in the posting")

        # The dollar invoice: dollars, the rate (USD per EUR) and the euro amount.
        r = self._by(records, "8200", self.dollars.number)
        self.assertEqual(r[:9], [
            "1000,00", '"S"', '"USD"', "1,111111", "900,00", '"EUR"', str(personal[self.acme.id]), "8200", '"191"',
        ])

        # An untaxed sale on the automatic 8400 suspends its automatic: key 40.
        r = self._by(records, "8400", self.untaxed.number)
        self.assertEqual(r[:9], ["50,00", '"S"', "", "", "", "", "10000", "8400", '"40"'])

        # The payment cites the invoice it settles, so DATEV clears the open item.
        payments = [r for r in records if r[7] == "10000" and r[0] == "1404,00"]
        self.assertEqual(len(payments), 1)
        self.assertEqual((payments[0][1], payments[0][8], payments[0][10]), ('"S"', "", f'"{self.domestic.number}"'))
        self.assertTrue(re.fullmatch(r"\d{4}", payments[0][6]), payments[0][6])

        # Windows-1252, not UTF-8.
        raw = next(data for name, data in files.items() if name.startswith("EXTF_Buchungsstapel_"))
        self.assertIn('"Müller GmbH"'.encode("cp1252"), raw)
        self.assertNotIn('Müller'.encode("utf-8"), raw)

    async def test_a_credit_note_takes_the_revenue_back(self):
        invoice = await self._document(self.mueller, [("Ware", 100.0, "8200", "de_mwst_19")])
        note = await self._document(
            self.mueller, [("Retoure", 100.0, "8200", "de_mwst_19")], doc_type="Credit Note",
            source_document=invoice.number, credit_reason="Ware zurückgegeben",
        )
        records = [_fields(line) for line in self._bookings(await self._files())[2:-1]]
        r = self._by(records, "8200", note.number)
        # The revenue is debited: it is the taxed side, so the customer is the account, on Haben.
        self.assertEqual(r[:9], ["119,00", '"H"', "", "", "", "", "10000", "8200", '"3"'])

    async def test_customers_vendors_and_labels(self):
        await self._month()
        files = await self._files()
        contacts = next(data for name, data in files.items() if "Debitoren" in name).decode("cp1252").split("\r\n")
        header = _fields(contacts[0])
        self.assertEqual(header[:5], ['"EXTF"', "700", "16", '"Debitoren/Kreditoren"', "5"])
        self.assertEqual(header[14:16], ["", ""], "master data has no period")
        self.assertEqual(len(_fields(contacts[1])), 254)
        rows = {_fields(line)[0]: _fields(line) for line in contacts[2:-1]}
        self.assertTrue(all(len(row) == 254 for row in rows.values()))
        mueller = rows["10000"]
        self.assertEqual(mueller[1:10], [
            '"Müller GmbH"', "", "", "", "", '"2"', '"Müller GmbH"', '"DE"', '"129273398"',
        ])
        self.assertEqual(mueller[14:20], ['"STR"', '"Torstraße 12"', "", '"10119"', '"Berlin"', '"DE"'])
        self.assertEqual(mueller[32], '"buchhaltung@mueller.example"')
        dutch = next(row for row in rows.values() if row[1] == '"Dutch Consulting BV"')
        self.assertTrue(dutch[0].startswith("7"))
        self.assertEqual(dutch[8:10], ['"NL"', '"123456789B01"'])

        labels = next(data for name, data in files.items() if "Kontenbeschriftungen" in name).decode("cp1252").split("\r\n")
        self.assertEqual(_fields(labels[0])[:5], ['"EXTF"', "700", "20", '"Kontenbeschriftungen"', "3"])
        self.assertEqual(labels[1], "Konto;Kontenbeschriftung;Sprach-ID;Kontenbeschriftung lang")
        self.assertIn('8400;"Erlöse 19 % USt";"de-DE";"Erlöse 19 % USt"', labels)
        self.assertIn('4930;"Bürobedarf";"de-DE";"Bürobedarf"', labels)
        self.assertEqual(len(labels[2:-1]), len({_fields(line)[0] for line in labels[2:-1]}), "one label per account")

    async def test_a_contact_keeps_its_number(self):
        await get_model("DatevPersonalAccount").create(
            company=self.company.id, contact=self.mueller.id, kind="Customer", number=12345,
        )
        await self._document(self.mueller, [("Ware", 100.0, "8200", "de_mwst_19")])
        first = self._bookings(await self._files(include_contacts=False, include_account_labels=False))
        second = self._bookings(await self._files(include_contacts=False, include_account_labels=False))
        self.assertEqual(_fields(first[2])[6], "12345")
        self.assertEqual(first[2:], second[2:])
        rows = await get_model("DatevPersonalAccount").filter(company=self.company.id).all()
        self.assertEqual(len(rows), 1, "a contact is numbered once, not per export")

    async def test_a_tax_without_a_key_stops_the_export(self):
        await self._document(self.mueller, [("Buch", 100.0, "8200", "de_mwst_7")])
        await self.taxes["de_mwst_7"].update(datev_tax_key=None)
        with self.assertRaises(UserError) as caught:
            await self._files()
        self.assertIn("MwSt 7%", str(caught.exception))

    async def test_a_different_tax_on_an_automatic_account_stops_the_export(self):
        document = await self._document(self.mueller, [("Buch", 100.0, "8400", "de_mwst_7")])
        with self.assertRaises(UserError) as caught:
            await self._files()
        self.assertIn(document.number, str(caught.exception))

    async def test_the_shipped_taxes_have_their_keys(self):
        expected = {
            "de_mwst_19": "3", "de_mwst_7": "2", "de_mwst_0": "100", "de_input_mwst_19": "9",
            "de_input_mwst_7": "8", "de_mwst_ig_lieferung": "11", "de_mwst_eu_leistung": "47",
            "de_mwst_ausfuhr": "173", "de_mwst_nicht_steuerbar": "191", "de_input_ig_erwerb_19": "19",
            "de_input_ig_erwerb_7": "18", "de_input_13b_eu_19": "506", "de_input_13b_eu_7": "507",
            "de_input_13b_drittland_19": "511", "de_input_13b_drittland_7": "512",
            "de_mwst_steuerfrei": "181", "de_mwst_steuerfrei_vermietung": "184",
            "de_mwst_steuerfrei_heilbehandlung": "181", "de_mwst_steuerfrei_mit_vst": "1",
            "de_mwst_13b_leistung": "202", "de_mwst_dreieck": "233", "de_mwst_ig_neufahrzeug": "232",
            "de_mwst_uneinbringlich_19": "5003", "de_mwst_uneinbringlich_7": "5002",
            "de_input_uneinbringlich_19": "5009", "de_input_uneinbringlich_7": "5008",
            "de_input_ig_erwerb_0": "700", "de_input_ig_erwerb_steuerfrei": "781",
            "de_input_ig_neufahrzeug_19": "721", "de_input_13b_inland_19": "526",
            "de_input_13b_grest_19": "521", "de_input_dreieck_19": "731",
            # The 16 % / 5 % of the second half of 2020 (UStVA 35/36, 66, 95/98).
            "de_mwst_16": "5", "de_mwst_5": "4", "de_input_mwst_16": "7", "de_input_mwst_5": "6",
            "de_input_ig_erwerb_16": "17", "de_input_ig_erwerb_5": "16",
        }
        self.assertEqual({k: self.taxes[k].datev_tax_key for k in expected}, expected)
        untaxed = ("de_kleinunternehmer", "de_mwst_14c", "de_mwst_nachsteuer", "de_ustva_sondervorauszahlung",
                   "de_input_berichtigung_15a", "de_input_eust_19", "de_input_eust_7", "de_input_pauschal_23a")
        self.assertEqual([k for k in untaxed if not self.taxes[k].datev_untaxed], [])
        # A tax DATEV's standard key table has no answer for says so in the file, with the
        # reason — and only those may be left without a key.
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "datev_tax_keys.yaml")) as f:
            entries = yaml.safe_load(f)
        no_key = sorted(entry["tax"] for entry in entries if entry.get("no_key"))
        self.assertEqual(no_key, sorted([
            "de_mwst_24_nr1", "de_mwst_24_nr2", "de_mwst_24_nr3", "de_mwst_24_ig", "de_mwst_24_ig_forst",
            "de_mwst_ig_neufahrzeug_2a", "de_input_fahrzeuglieferer_15_4a",
        ]))
        unmapped = sorted(k for k, tax in self.taxes.items() if not (tax.datev_tax_key or tax.datev_untaxed))
        self.assertEqual(unmapped, no_key, "every shipped German tax has its DATEV answer")

    async def test_a_tax_datev_has_no_key_for_stops_the_export(self):
        """A § 24 flat-rate supply has no key in DATEV's standard table: exporting it without
        one would put it on no line of the adviser's return, so the export names it."""
        await self._document(self.mueller, [("Wein", 100.0, "8200", "de_mwst_24_nr2")])
        with self.assertRaises(UserError) as caught:
            await self._files()
        self.assertIn(self.taxes["de_mwst_24_nr2"].name, str(caught.exception))

    async def test_the_flat_rate_input_tax_is_a_posting_to_its_account(self):
        """§ 23a: booked by journal entry on DATEV's account for it, which carries Kz 63."""
        Account = get_model("Account")
        flat = await Account.filter(identifier="de_vat_input_23a").first()
        payable = await Account.filter(identifier="vat_payable_19").first()
        journal = await get_model("Journal").resolve_default(self.company.id, "Miscellaneous")
        JournalEntryLine = get_model("JournalEntryLine")
        with as_company(self.company.id):
            entry = (await get_model("JournalEntry").create(
                date=self.today, journal=journal.id, currency=self.eur.id, state="Draft",
            ))[0]
            await JournalEntryLine.create(entry=entry.id, account=flat.id, debit=70.0, credit=0.0,
                                          label="Vorsteuerpauschale", tax=self.taxes["de_input_pauschal_23a"].id)
            await JournalEntryLine.create(entry=entry.id, account=payable.id, debit=0.0, credit=70.0, label="USt")
            await entry.post()
        records = [_fields(line) for line in self._bookings(await self._files())[2:-1]]
        code = await self._code("de_vat_input_23a")
        self.assertEqual(code, "1587")
        found = [r for r in records if r[6] == code]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][:9], ["70,00", '"S"', "", "", "", "", code, await self._code("vat_payable_19"), ""])

    async def _code(self, identifier):
        account = await get_model("Account").filter(identifier=identifier).first()
        with as_company(self.company.id):
            account = await get_model("Account").filter(id=account.id).first()
        return account.display_code

    async def test_import_vat_goes_to_its_own_accounts(self):
        bill = await self._document(self.acme, [("Maschine", 1000.0, "4980", "de_input_eust_19", 1000.0)],
                                    doc_type="Vendor Bill")
        records = [_fields(line) for line in self._bookings(await self._files())[2:-1]]
        vendor = str((await get_model("DatevPersonalAccount").filter(
            company=self.company.id, contact=self.acme.id).first()).number)
        # The goods without a key; the import VAT from the entstandene EUSt to its clearing.
        r = [x for x in records if x[6] == "4980" and x[10] == f'"{bill.number}"']
        self.assertEqual([x[:9] for x in r], [["1000,00", '"S"', "", "", "", "", "4980", vendor, ""]])
        import_vat, clearing = await self._code("de_import_vat"), await self._code("de_import_vat_clearing")
        r = self._by(records, clearing, bill.number)
        self.assertEqual(r[:9], ["190,00", '"S"', "", "", "", "", import_vat, clearing, ""])
        self.assertEqual(len([x for x in records if x[10] == f'"{bill.number}"']), 2)

    async def test_the_special_prepayment_is_a_posting_to_its_account(self):
        Account = get_model("Account")
        prepayment = await Account.filter(identifier="de_vat_special_prepayment").first()
        payable = await Account.filter(identifier="vat_payable_19").first()
        journal = await get_model("Journal").resolve_default(self.company.id, "Miscellaneous")
        JournalEntryLine = get_model("JournalEntryLine")
        with as_company(self.company.id):
            entry = (await get_model("JournalEntry").create(
                date=self.today, journal=journal.id, currency=self.eur.id, state="Draft",
            ))[0]
            await JournalEntryLine.create(entry=entry.id, account=payable.id, debit=500.0, credit=0.0, label="USt")
            await JournalEntryLine.create(entry=entry.id, account=prepayment.id, debit=0.0, credit=500.0,
                                          label="Sondervorauszahlung", tax=self.taxes["de_ustva_sondervorauszahlung"].id)
            await entry.post()
        records = [_fields(line) for line in self._bookings(await self._files())[2:-1]]
        code = await self._code("de_vat_special_prepayment")
        found = [r for r in records if r[7] == code]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][:9], ["500,00", '"S"', "", "", "", "", await self._code("vat_payable_19"), code, ""])

    async def test_a_bad_debt_goes_under_the_reduction_key(self):
        invoice = await self._document(self.mueller, [("Ware", 100.0, "8200", "de_mwst_19"),
                                                      ("Ware", 200.0, "8400", "de_mwst_19")])
        note = await self._document(
            self.mueller, [("Ausfall", 100.0, "8200", "de_mwst_uneinbringlich_19"),
                           ("Ausfall", 200.0, "8400", "de_mwst_uneinbringlich_19")], doc_type="Credit Note",
            source_document=invoice.number, credit_reason="Kunde insolvent",
        )
        records = [_fields(line) for line in self._bookings(await self._files())[2:-1]]
        # 5 + Umsatzsteuer 19 % on a plain account; 5000 on the automatic 8400, which carries the key.
        self.assertEqual(self._by(records, "8200", note.number)[:9],
                         ["119,00", '"H"', "", "", "", "", "10000", "8200", '"5003"'])
        self.assertEqual(self._by(records, "8400", note.number)[:9],
                         ["238,00", '"H"', "", "", "", "", "10000", "8400", '"5000"'])

    async def test_the_settings_are_required(self):
        await get_model("CompanyConfig").set_value("datev_client_number", None, self.company.id)
        with self.assertRaises(UserError) as caught:
            await self._files()
        self.assertIn("DATEV Client Number", str(caught.exception))

    async def test_the_download_is_a_zip_of_the_files(self):
        await self._document(self.mueller, [("Ware", 100.0, "8200", "de_mwst_19")])
        wizard = await self._wizard()
        with as_company(self.company.id):
            action = await wizard.action_download_datev()
        self.assertEqual((action["type"], action["mimetype"]), ("file_download", "application/zip"))
        self.assertTrue(action["filename"].startswith("DATEV_55003_"))
        archive = zipfile.ZipFile(io.BytesIO(base64.b64decode(action["content"])))
        self.assertEqual(len(archive.namelist()), 3)
        self.assertTrue(all(name.startswith("EXTF_") and name.endswith(".csv") for name in archive.namelist()))
