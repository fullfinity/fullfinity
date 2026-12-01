# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Bank statement file import — parser unit tests + end-to-end wizard tests.

Covers CSV (single-amount and debit/credit columns), OFX (1.x SGML shape), ISO 20022
CAMT.053, amount/date normalisation, and the full wizard flow (upload -> create
BankStatement + lines)."""

import base64

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError

from fullfinity.enterprise.accounting.models._bank_import_parsers import (
    parse_bank_file,
    parse_csv,
    parse_ofx,
    parse_camt,
    _parse_amount,
    _parse_date,
    BankImportError,
)


CSV_SINGLE_AMOUNT = """Date,Description,Reference,Amount
2026-01-03,Coffee Shop,TX001,-4.50
2026-01-05,Salary ACME,TX002,3200.00
2026-01-09,Refund Store,TX003,"1,250.75"
"""

CSV_DEBIT_CREDIT = """Transaction Date;Narrative;Paid Out;Paid In
03/01/2026;Coffee Shop;4.50;
05/01/2026;Salary ACME;;3200.00
09/01/2026;Refund Store;;1250.75
"""

OFX_SAMPLE = """OFXHEADER:100
DATA:OFXSGML
VERSION:102

<OFX>
<BANKMSGSRSV1><STMTTRNRS><STMTRS>
<CURDEF>USD
<BANKACCTFROM><ACCTID>123456789</BANKACCTFROM>
<BANKTRANLIST>
<DTSTART>20260101
<DTEND>20260131
<STMTTRN>
<TRNTYPE>DEBIT
<DTPOSTED>20260103120000
<TRNAMT>-4.50
<FITID>TX001
<NAME>Coffee Shop
<MEMO>Card purchase
</STMTTRN>
<STMTTRN>
<TRNTYPE>CREDIT
<DTPOSTED>20260105
<TRNAMT>3200.00
<FITID>TX002
<NAME>Salary ACME
</STMTTRN>
</BANKTRANLIST>
<LEDGERBAL>
<BALAMT>3195.50
<DTASOF>20260131
</LEDGERBAL>
</STMTRS></STMTTRNRS></BANKMSGSRSV1>
</OFX>
"""

CAMT_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">
  <BkToCstmrStmt>
    <Stmt>
      <Acct><Ccy>EUR</Ccy></Acct>
      <FrToDt><FrDt>2026-01-01</FrDt><ToDt>2026-01-31</ToDt></FrToDt>
      <Bal>
        <Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp>
        <Amt Ccy="EUR">1000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>
      </Bal>
      <Bal>
        <Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp>
        <Amt Ccy="EUR">4195.50</Amt><CdtDbtInd>CRDT</CdtDbtInd>
      </Bal>
      <Ntry>
        <Amt Ccy="EUR">4.50</Amt>
        <CdtDbtInd>DBIT</CdtDbtInd>
        <BookgDt><Dt>2026-01-03</Dt></BookgDt>
        <NtryDtls><TxDtls>
          <Refs><AcctSvcrRef>TX001</AcctSvcrRef></Refs>
          <RmtInf><Ustrd>Coffee Shop</Ustrd></RmtInf>
        </TxDtls></NtryDtls>
      </Ntry>
      <Ntry>
        <Amt Ccy="EUR">3200.00</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd>
        <BookgDt><Dt>2026-01-05</Dt></BookgDt>
        <NtryDtls><TxDtls>
          <Refs><AcctSvcrRef>TX002</AcctSvcrRef></Refs>
          <RmtInf><Ustrd>Salary ACME</Ustrd></RmtInf>
        </TxDtls></NtryDtls>
      </Ntry>
    </Stmt>
  </BkToCstmrStmt>
</Document>
"""


class TestAmountAndDateParsing(TestCase):
    async def test_amounts(self):
        self.assertAlmostEqual(_parse_amount("-4.50"), -4.50)
        self.assertAlmostEqual(_parse_amount("1,250.75"), 1250.75)   # US grouping
        self.assertAlmostEqual(_parse_amount("1.234,56"), 1234.56)   # European grouping
        self.assertAlmostEqual(_parse_amount("(99.00)"), -99.00)     # parenthesised
        self.assertAlmostEqual(_parse_amount("$1,000"), 1000.0)      # currency symbol
        self.assertAlmostEqual(_parse_amount("50.00 DR"), -50.0)     # trailing marker
        self.assertAlmostEqual(_parse_amount("50,00"), 50.0)         # comma decimal
        self.assertIsNone(_parse_amount(""))

    async def test_dates(self):
        from datetime import date as _d
        self.assertEqual(_parse_date("2026-01-31"), _d(2026, 1, 31))
        self.assertEqual(_parse_date("31/01/2026"), _d(2026, 1, 31))
        self.assertEqual(_parse_date("20260131120000"), _d(2026, 1, 31))  # OFX datetime
        self.assertEqual(_parse_date("2026-01-31T12:00:00"), _d(2026, 1, 31))
        self.assertEqual(_parse_date("13/02/2026", "%d/%m/%Y"), _d(2026, 2, 13))
        self.assertIsNone(_parse_date("not-a-date"))


class TestCsvParser(TestCase):
    async def test_single_amount_column(self):
        parsed = parse_csv(CSV_SINGLE_AMOUNT)
        self.assertEqual(parsed["detected_format"], "CSV")
        self.assertEqual(len(parsed["lines"]), 3)
        self.assertAlmostEqual(parsed["lines"][0]["amount"], -4.50)
        self.assertAlmostEqual(parsed["lines"][2]["amount"], 1250.75)
        self.assertEqual(parsed["lines"][0]["reference"], "TX001")
        self.assertEqual(parsed["date_from"].isoformat(), "2026-01-03")
        self.assertEqual(parsed["date_to"].isoformat(), "2026-01-09")

    async def test_debit_credit_columns(self):
        parsed = parse_csv(CSV_DEBIT_CREDIT)
        self.assertEqual(len(parsed["lines"]), 3)
        # Paid Out -> negative, Paid In -> positive.
        self.assertAlmostEqual(parsed["lines"][0]["amount"], -4.50)
        self.assertAlmostEqual(parsed["lines"][1]["amount"], 3200.00)
        self.assertAlmostEqual(parsed["lines"][2]["amount"], 1250.75)

    async def test_missing_date_column_errors(self):
        with self.assertRaises(BankImportError):
            parse_csv("Foo,Bar\n1,2\n")


class TestOfxParser(TestCase):
    async def test_ofx(self):
        parsed = parse_ofx(OFX_SAMPLE)
        self.assertEqual(parsed["detected_format"], "OFX")
        self.assertEqual(parsed["currency_code"], "USD")
        self.assertEqual(len(parsed["lines"]), 2)
        self.assertAlmostEqual(parsed["lines"][0]["amount"], -4.50)
        self.assertEqual(parsed["lines"][0]["reference"], "TX001")
        self.assertIn("Coffee Shop", parsed["lines"][0]["description"])
        self.assertAlmostEqual(parsed["closing_balance"], 3195.50)
        self.assertEqual(parsed["date_to"].isoformat(), "2026-01-31")


class TestCamtParser(TestCase):
    async def test_camt(self):
        parsed = parse_camt(CAMT_SAMPLE)
        self.assertEqual(parsed["detected_format"], "CAMT.053")
        self.assertEqual(parsed["currency_code"], "EUR")
        self.assertEqual(len(parsed["lines"]), 2)
        self.assertAlmostEqual(parsed["lines"][0]["amount"], -4.50)   # DBIT
        self.assertAlmostEqual(parsed["lines"][1]["amount"], 3200.00)  # CRDT
        self.assertEqual(parsed["lines"][0]["description"], "Coffee Shop")
        self.assertAlmostEqual(parsed["opening_balance"], 1000.00)
        self.assertAlmostEqual(parsed["closing_balance"], 4195.50)

    async def test_autodetect_dispatch(self):
        self.assertEqual(parse_bank_file("x.ofx", OFX_SAMPLE)["detected_format"], "OFX")
        self.assertEqual(parse_bank_file("x.xml", CAMT_SAMPLE)["detected_format"], "CAMT.053")
        self.assertEqual(parse_bank_file("x.csv", CSV_SINGLE_AMOUNT)["detected_format"], "CSV")


def _as_upload(text, filename, content_type="text/csv"):
    """Build the wizard File payload: ``filename;content_type;base64,<data>``."""
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"{filename};{content_type};base64,{b64}"


class TestImportWizard(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Journal = get_model("Journal")
        cls.journal = await Journal.filter(type__eq="Bank").first()

    async def _run(self, upload):
        Wizard = get_model("BankStatementImportWizard")
        wizard = await Wizard.new({"journal": self.journal.id, "upload_file": upload})
        return await wizard.action_import()

    async def test_import_csv_creates_statement(self):
        if not self.journal:
            self.skipTest("no bank journal fixture")
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")

        result = await self._run(_as_upload(CSV_SINGLE_AMOUNT, "jan.csv"))
        # A RESOLVED action payload, which is what the client can act on — the wizard
        # returns `get_action(...)` like every other action method. So the type is
        # `window_action`, the string handle is `identifier` (`action` carries the
        # numeric id), and the record it opens is `record_id`.
        self.assertEqual(result["type"], "window_action")
        self.assertEqual(result["identifier"], "bank_statement_action")
        stmt_id = result["record_id"]

        stmt = await BankStatement.filter(id=stmt_id).first()
        self.assertIsNotNone(stmt)
        self.assertEqual(stmt.state, "Draft")
        lines = await BankStatementLine.filter(statement=stmt_id).all()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(l.status == "Unmatched" for l in lines))
        self.assertAlmostEqual(sum(l.amount for l in lines), -4.50 + 3200.00 + 1250.75, places=2)

    async def test_import_camt_sets_balances(self):
        if not self.journal:
            self.skipTest("no bank journal fixture")
        BankStatement = get_model("BankStatement")
        result = await self._run(_as_upload(CAMT_SAMPLE, "jan.xml", "application/xml"))
        stmt = await BankStatement.filter(id=result["record_id"]).first()
        self.assertAlmostEqual(stmt.opening_balance, 1000.00, places=2)
        self.assertAlmostEqual(stmt.closing_balance, 4195.50, places=2)

    async def test_import_without_file_errors(self):
        if not self.journal:
            self.skipTest("no bank journal fixture")
        Wizard = get_model("BankStatementImportWizard")
        wizard = await Wizard.new({"journal": self.journal.id})
        with self.assertRaises(UserError):
            await wizard.action_import()

    async def test_the_same_file_twice_is_refused(self):
        """Importing an export a second time created a second statement with every line
        doubled, and said nothing."""
        if not self.journal:
            self.skipTest("no bank journal fixture")
        await self._run(_as_upload(CSV_SINGLE_AMOUNT, "jan.csv"))
        with self.assertRaises(UserError):
            await self._run(_as_upload(CSV_SINGLE_AMOUNT, "jan-again.csv"))

    async def test_an_overlapping_file_imports_only_what_is_new(self):
        if not self.journal:
            self.skipTest("no bank journal fixture")
        BankStatementLine = get_model("BankStatementLine")
        await self._run(_as_upload(CSV_SINGLE_AMOUNT, "jan.csv"))
        overlapping = CSV_SINGLE_AMOUNT + "2026-01-12,Coffee Shop,TX004,-4.50\n"
        result = await self._run(_as_upload(overlapping, "jan-later.csv"))
        lines = await BankStatementLine.filter(statement=result["record_id"]).all()
        self.assertEqual([l.reference for l in lines], ["TX004"])

    async def test_opens_on_the_bank_journal(self):
        """The wizard opened on a required blank Bank Account; it starts on the acting
        company's Bank journal now."""
        import uuid
        from fullfinity.engine.base import as_company

        u = uuid.uuid4().hex[:6]
        company = await get_model("Company").create(name=f"Import Co {u}")
        with as_company(company.id):
            expected = await get_model("Journal").resolve_default(company.id, "Bank")
            defaults = await get_model("BankStatementImportWizard")._default_get()
        self.assertIsNotNone(expected, "a new company is given a Bank journal")
        self.assertEqual(defaults.get("journal").id, expected.id)
        self.assertEqual(defaults.get("journal").type, "Bank")

    async def test_preview_populates(self):
        if not self.journal:
            self.skipTest("no bank journal fixture")
        Wizard = get_model("BankStatementImportWizard")
        wizard = await Wizard.new(
            {"journal": self.journal.id, "upload_file": _as_upload(CSV_SINGLE_AMOUNT, "jan.csv")}
        )
        await wizard.compute_preview()
        self.assertEqual(wizard.preview_count, 3)
        self.assertEqual(wizard.detected_format, "CSV")
        self.assertEqual(wizard.parse_error, "")

    async def test_import_button_on_statements_opens_the_wizard(self):
        """Import is a button on the Bank Statements list, not a menu of its own: it needs
        no selection and opens the same import wizard."""
        action = await get_model("BankStatement").action_import()
        self.assertEqual(action["model"], "BankStatementImportWizard")


class TestImportDuplicateKeyPrecision(TestCase):
    """A re-import is recognised at the statement currency's own precision.

    The "already imported" key rounded amounts to two decimals, so on a dinar account
    (three decimals) a new transaction of 1.004 matched a held 1.001 on the same date,
    reference and description, and was skipped as already imported — silently dropped."""

    async def test_fils_apart_is_a_different_transaction(self):
        import uuid
        from fullfinity.engine.base import as_company

        Currency = get_model("Currency")
        bhd = await Currency.filter(name="BHD").include_archived().first()
        if not bhd.active:
            await bhd.update(active=True)
        company = await get_model("Company").create(name=f"Fils Bank {uuid.uuid4().hex[:6]}", currency=bhd.id)
        with as_company(company.id):
            journal = await get_model("Journal").resolve_default(company.id, "Bank")
            Wizard = get_model("BankStatementImportWizard")
            first = "Date,Description,Reference,Amount\n2026-02-03,Card Fee,TX900,-1.001\n"
            await (await Wizard.new({"journal": journal.id, "upload_file": _as_upload(first, "a.csv")})).action_import()
            second = "Date,Description,Reference,Amount\n2026-02-03,Card Fee,TX900,-1.004\n"
            result = await (
                await Wizard.new({"journal": journal.id, "upload_file": _as_upload(second, "b.csv")})
            ).action_import()
        lines = await get_model("BankStatementLine").filter(statement=result["record_id"]).all()
        self.assertEqual([l.amount for l in lines], [-1.004])
