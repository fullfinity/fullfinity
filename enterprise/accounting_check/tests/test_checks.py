# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Check printing, the check register and Positive Pay.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting_check
"""
from datetime import date

from fullfinity.engine.base import UserError, as_company, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.accounting_check.models._check_text import (
    amount_in_figures, amount_in_words, build_positive_pay, number_in_words,
)
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class TestCheckText(TestCase):
    async def test_words(self):
        self.assertEqual(number_in_words(0), "Zero")
        self.assertEqual(number_in_words(15), "Fifteen")
        self.assertEqual(number_in_words(21), "Twenty-One")
        self.assertEqual(number_in_words(100), "One Hundred")
        self.assertEqual(number_in_words(1001), "One Thousand One")
        self.assertEqual(number_in_words(1_000_000), "One Million")
        self.assertEqual(
            number_in_words(2_345_678_910),
            "Two Billion Three Hundred Forty-Five Million Six Hundred Seventy-Eight Thousand Nine Hundred Ten",
        )

    async def test_legal_amount_line(self):
        self.assertEqual(amount_in_words(1234.56), "One Thousand Two Hundred Thirty-Four and 56/100")
        self.assertEqual(amount_in_words(0.07), "Zero and 07/100")
        self.assertEqual(amount_in_words(1.005), "One and 01/100")  # rounds half up, to the cent
        self.assertEqual(amount_in_figures(1234.5), "**1,234.50")

    async def test_positive_pay_csv(self):
        rows = [
            {"account": "000123", "number": "1001", "date": date(2026, 11, 25), "amount": 1500.5,
             "payee": "Widget, Inc.", "voided": False},
            {"account": "000123", "number": "1002", "date": date(2026, 11, 25), "amount": 10,
             "payee": "Jane", "voided": True},
        ]
        text = build_positive_pay(rows)
        self.assertEqual(text.split("\r\n")[:3], [
            "Account Number,Check Number,Issue Date,Amount,Payee,Record Type",
            '000123,1001,11/25/2026,1500.50,"Widget, Inc.",I',
            "000123,1002,11/25/2026,10.00,Jane,V",
        ])
        text = build_positive_pay(rows, date_format="YYMMDD", amount_format="Cents (123456)", header=False,
                                  include_payee=False, issue_code="320", void_code="370")
        self.assertEqual(text.split("\r\n")[0], "000123,1001,261125,150050,320")


class CheckTestBase(PaymentTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.check = await get_model("PaymentMethod").filter(code="check").get()
        cls.company_bank = await get_model("BankAccount").create(
            bank_name="First Bank", routing_number="021000021", account_number="555000111",
            company=cls.company.id,
        )
        await cls.bank_journal.update(
            outbound_payment_method=cls.check.id, bank_account=cls.company_bank.id, check_next_number=5001,
        )
        await cls.vendor.update(street="1 Supply Way", city="Springfield", zip="62701")

    async def _pay(self, amount):
        bill = await self._create_posted_bill(total_line_amount=amount)
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": bill.id, "amount": bill.total_due, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.usd.id, "invoice_number": bill.number,
            "amount_due": bill.total_due, "invoice_total": bill.total_amount,
        })
        await wizard.action_confirm()
        payment = await get_model("Payment").filter(contact=self.vendor.id, state="Posted").last()
        return bill, payment

    async def _print(self, payments, first_number=None):
        Payment = get_model("Payment")
        action = await Payment.action_print_checks(payments)
        wizard = await get_model("PrintChecksWizard").new(
            await get_model("PrintChecksWizard")._default_get(action["ctx"])
        )
        if first_number is not None:
            wizard.first_number = first_number
        return await wizard.action_print()


class TestPrintChecks(CheckTestBase):
    async def test_print_numbers_registers_and_renders(self):
        bill, p1 = await self._pay(1234.56)
        _, p2 = await self._pay(20.0)
        self.assertEqual(p1.payment_method_id, self.check.id)

        result = await self._print([p1, p2])
        self.assertEqual(result["type"], "report")
        self.assertEqual(result["instance_ids"], [p1.id, p2.id])

        Payment = get_model("Payment")
        p1 = await Payment.filter(id=p1.id).first()
        p2 = await Payment.filter(id=p2.id).first()
        self.assertEqual((p1.check_number, p2.check_number), ("5001", "5002"))
        journal = await get_model("Journal").filter(id=self.bank_journal.id).first()
        self.assertEqual(journal.check_next_number, 5003)
        checks = await get_model("IssuedCheck").filter(journal=self.bank_journal.id).order_by("number ASC").all()
        self.assertEqual([(c.number, c.state, c.amount) for c in checks],
                         [("5001", "Issued", p1.total_amount), ("5002", "Issued", p2.total_amount)])

        from fullfinity.engine.reports import generate_pdf_bytes
        with as_company(self.company.id):
            html, _filename, _media = await generate_pdf_bytes(
                report_id=result["report_id"], model="Payment", instance_ids=[p1.id], force_html=True,
            )
        html = html.decode("utf-8")
        self.assertIn(amount_in_words(p1.total_amount), html)
        self.assertIn(amount_in_figures(p1.total_amount), html)
        self.assertIn("1 Supply Way", html, "the payee address prints for a window envelope")
        self.assertIn(bill.number, html, "the stub lists the bill paid")

    async def test_printed_check_cannot_be_printed_or_rerouted_again(self):
        _, payment = await self._pay(50.0)
        await self._print([payment])
        payment = await get_model("Payment").filter(id=payment.id).first()
        with self.assertRaises(UserError):
            await get_model("Payment").action_print_checks([payment])
        with self.assertRaises(UserError):
            await payment.update(payment_method=None)

    async def test_void_frees_the_payment_but_not_the_number(self):
        _, payment = await self._pay(75.0)
        await self._print([payment])
        payment = await get_model("Payment").filter(id=payment.id).first()
        await get_model("Payment").action_void_check([payment])

        payment = await get_model("Payment").filter(id=payment.id).first()
        self.assertIsNone(payment.issued_check_id)
        self.assertFalse(payment.check_number)
        voided = await get_model("IssuedCheck").filter(journal=self.bank_journal.id, number="5001").first()
        self.assertEqual(voided.state, "Voided")

        # The reprint takes the next number; the voided one is never reused.
        await self._print([payment])
        payment = await get_model("Payment").filter(id=payment.id).first()
        self.assertEqual(payment.check_number, "5002")
        with self.assertRaises(UserError):
            _, other = await self._pay(5.0)
            await self._print([other], first_number=5001)

    async def test_cancelling_the_payment_voids_its_check(self):
        bill, payment = await self._pay(90.0)
        await self._print([payment])
        payment = await get_model("Payment").filter(id=payment.id).first()
        await payment.cancel()
        check = await get_model("IssuedCheck").filter(payment=payment.id).first()
        self.assertEqual(check.state, "Voided")
        bill = await get_model("FinancialDocument").filter(id=bill.id).first()
        self.assertNotEqual(bill.payment_status, "Paid")

    async def test_only_check_payments_print(self):
        _, payment = await self._pay(10.0)
        await payment.update(payment_method=None)
        with self.assertRaises(UserError):
            await get_model("Payment").action_print_checks([payment])


class TestChecksAsBookkeeper(CheckTestBase):
    """Printing and voiding as a real bookkeeper — ACL and the posted-payment freeze ON."""

    async def _as_bookkeeper(self):
        user = await self.role_user("invoicing_bookkeeper", email="check_bookkeeper@test.fullfinity")
        await user.update(default_company=self.company.id, allowed_companies=[["link", [self.company.id]]])
        return self.act_as_role("invoicing_bookkeeper", email="check_bookkeeper@test.fullfinity")

    async def test_bookkeeper_prints_and_voids(self):
        _, payment = await self._pay(42.0)
        async with await self._as_bookkeeper():
            await self._print([payment])
            payment = await get_model("Payment").filter(id=payment.id).first()
            self.assertEqual(payment.check_number, "5001")
            await get_model("Payment").action_void_check([payment])
        check = await get_model("IssuedCheck").filter(journal=self.bank_journal.id, number="5001").first()
        self.assertEqual(check.state, "Voided")


class TestPositivePay(CheckTestBase):
    async def _file(self):
        return await get_model("PositivePayFile").create(journal=self.bank_journal.id, company=self.company.id)

    async def _text(self, ppf):
        from fullfinity.engine.filestore import backend
        ppf = await get_model("PositivePayFile").filter(id=ppf.id).first()
        attachment = await get_model("Attachment").filter(id=ppf.file).first()
        return (await backend().get(attachment.filepath)).decode("utf-8")

    async def test_issues_then_voids_each_reported_once(self):
        _, p1 = await self._pay(100.0)
        _, p2 = await self._pay(200.0)
        await self._print([p1, p2])

        first = await self._file()
        await first.action_generate()
        lines = (await self._text(first)).strip().split("\r\n")
        self.assertEqual(len(lines), 3)  # header + two issues
        self.assertTrue(lines[1].startswith("555000111,5001,"))
        self.assertTrue(lines[1].endswith(",I"))

        # Nothing new: the next file has nothing to say.
        with self.assertRaises(UserError):
            await (await self._file()).action_generate()

        p1 = await get_model("Payment").filter(id=p1.id).first()
        await get_model("Payment").action_void_check([p1])
        second = await self._file()
        await second.action_generate()
        lines = (await self._text(second)).strip().split("\r\n")
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith("555000111,5001,"))
        self.assertTrue(lines[1].endswith(",V"))

    async def test_check_voided_before_reporting_is_sent_as_void_only(self):
        _, p1 = await self._pay(30.0)
        await self._print([p1])
        p1 = await get_model("Payment").filter(id=p1.id).first()
        await get_model("Payment").action_void_check([p1])
        ppf = await self._file()
        await ppf.action_generate()
        lines = (await self._text(ppf)).strip().split("\r\n")
        self.assertEqual([line.rsplit(",", 1)[1] for line in lines[1:]], ["V"])
        check = await get_model("IssuedCheck").filter(journal=self.bank_journal.id, number="5001").first()
        self.assertEqual(check.issue_reported_id, ppf.id)
        self.assertEqual(check.void_reported_id, ppf.id)


class TestCheckDemoData(TestCase):
    """A demo database shows every check screen with something on it: a printed check in the
    register, sent in a Positive Pay file, and a check payment still waiting to print."""

    async def test_demo_fills_every_check_screen(self):
        journal = await get_model("Journal").filter(identifier="bank_journal").get()
        issued = await get_model("IssuedCheck").filter(journal=journal.id).all()
        self.assertTrue(issued, "the Check Register has a demo check")
        self.assertTrue(all(c.issue_reported_id for c in issued), "and it was sent in Positive Pay")
        self.assertTrue(await get_model("PositivePayFile").filter(journal=journal.id, state="Generated").exists())
        waiting = await get_model("Payment").filter(
            type="Send", state="Posted", payment_method__code="check", issued_check__isnull=True,
        ).exists()
        self.assertTrue(waiting, "Checks to Print has a demo payment")
