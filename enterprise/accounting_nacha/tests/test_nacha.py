# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""ACH (NACHA) vendor payments.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting_nacha
"""
from datetime import date, datetime, timedelta

from fullfinity.engine.base import UserError, ValidationError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.accounting.models._bank_codes import aba_routing_is_valid
from fullfinity.enterprise.accounting_nacha.models._nacha import (
    NachaEntry, NachaError, NachaOriginator, build_nacha,
)
from fullfinity.enterprise.accounting_nacha.models.bank_account_nacha import add_banking_days
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase

# Real routing numbers with valid check digits.
CHASE_NY = "021000021"
FED_BOSTON = "011000015"
WELLS_CA = "121000248"


def _originator(**kw):
    base = dict(
        immediate_destination=CHASE_NY, destination_name="JPMORGAN CHASE",
        immediate_origin="1123456789", origin_name="ACME SUPPLY INC",
        company_id="1123456789", company_name="ACME SUPPLY", entry_description="VENDOR PAY",
        odfi_routing=CHASE_NY,
    )
    base.update(kw)
    return NachaOriginator(**base)


def _records(text):
    lines = text.split("\r\n")
    assert lines[-1] == ""
    return lines[:-1]


class TestRoutingNumbers(TestCase):
    async def test_valid(self):
        for rtn in (CHASE_NY, FED_BOSTON, WELLS_CA, "0210-0002-1"):
            self.assertTrue(aba_routing_is_valid(rtn), rtn)

    async def test_invalid(self):
        self.assertFalse(aba_routing_is_valid("021000022"))  # check digit off by one
        self.assertFalse(aba_routing_is_valid("02100002"))  # eight digits
        self.assertFalse(aba_routing_is_valid("02100002A"))


class TestNachaBuilder(TestCase):
    def _build(self, entries, **kw):
        return build_nacha(
            kw.pop("originator", _originator()), entries,
            effective_date=date(2026, 11, 27), created=datetime(2026, 11, 25, 9, 30), **kw,
        )

    async def test_structure_and_totals(self):
        built = self._build([
            NachaEntry(FED_BOSTON, "123456789", "Checking", 1500.25, "Widget Co", "PAY-0001", "BILL/2026/0001"),
            NachaEntry(WELLS_CA, "98765", "Savings", 99.99, "Jane Contractor", "PAY-0002", individual=True),
        ])
        rec = _records(built.text)
        self.assertTrue(all(len(r) == 94 for r in rec))
        self.assertEqual(len(rec) % 10, 0, "padded to a multiple of the blocking factor")
        kinds = "".join(r[0] for r in rec if r != "9" * 94)
        # file header, CCD batch (entry + addenda), PPD batch (entry), file control
        self.assertEqual(kinds, "15678" + "568" + "9")

        header = rec[0]
        self.assertEqual(header[3:13], " " + CHASE_NY)
        self.assertEqual(header[13:23], "1123456789")
        self.assertEqual(header[23:29], "261125")
        self.assertEqual(header[33], "A")
        self.assertEqual(header[34:40], "094101")

        ccd = rec[1]
        self.assertEqual(ccd[1:4], "220")  # credits only
        self.assertEqual(ccd[50:53], "CCD")
        self.assertEqual(ccd[53:63], "VENDOR PAY")
        self.assertEqual(ccd[69:75], "261127")  # effective entry date
        self.assertEqual(ccd[79:87], CHASE_NY[:8])

        entry = rec[2]
        self.assertEqual(entry[1:3], "22")  # checking credit
        self.assertEqual(entry[3:12], FED_BOSTON)
        self.assertEqual(entry[12:29], "123456789".ljust(17))
        self.assertEqual(entry[29:39], "0000150025")
        self.assertEqual(entry[54:76], "WIDGET CO".ljust(22))
        self.assertEqual(entry[78], "1")  # has an addenda
        self.assertEqual(entry[79:94], CHASE_NY[:8] + "0000001")
        addenda = rec[3]
        self.assertTrue(addenda.startswith("705BILL/2026/0001"))
        self.assertEqual(addenda[87:94], "0000001")

        ppd = rec[5]
        self.assertEqual(ppd[50:53], "PPD")
        self.assertEqual(rec[6][1:3], "32")  # savings credit

        control = rec[9 - 1]  # file control follows the PPD batch control
        self.assertEqual(control[0], "9")
        self.assertEqual(control[1:7], "000002")  # batches
        self.assertEqual(control[7:13], "000001")  # blocks
        self.assertEqual(control[13:21], "00000003")  # 2 entries + 1 addenda
        self.assertEqual(control[21:31], str(int(FED_BOSTON[:8]) + int(WELLS_CA[:8])).rjust(10, "0"))
        self.assertEqual(control[31:43], "0" * 12)  # no debits
        self.assertEqual(control[43:55], "000000160024")
        self.assertEqual(built.trace_numbers, [CHASE_NY[:8] + "0000001", CHASE_NY[:8] + "0000002"])

    async def test_prenote_is_zero_dollar_with_its_own_code(self):
        built = self._build([NachaEntry(FED_BOSTON, "555", "Savings", 0, "New Vendor", prenote=True)])
        entry = _records(built.text)[2]
        self.assertEqual(entry[1:3], "33")
        self.assertEqual(entry[29:39], "0" * 10)

    async def test_balanced_file_offsets_each_batch(self):
        built = self._build(
            [NachaEntry(FED_BOSTON, "123", "Checking", 10.00, "A Co")],
            originator=_originator(balanced=True, offset_routing=CHASE_NY, offset_account="4444"),
        )
        rec = _records(built.text)
        self.assertEqual(rec[1][1:4], "200")  # mixed debits and credits
        offset = rec[3]
        self.assertEqual(offset[1:3], "27")  # checking debit
        self.assertEqual(offset[29:39], "0000001000")
        control = rec[4]
        self.assertEqual(control[20:32], "000000001000")  # debits
        self.assertEqual(control[32:44], "000000001000")  # credits

    async def test_text_is_bank_safe(self):
        built = self._build([NachaEntry(FED_BOSTON, "123", "Checking", 1, "Café Ñandú — “Ltd”", "x")])
        self.assertTrue(built.text.isascii())
        name = _records(built.text)[2][54:76]
        self.assertTrue(name.startswith("CAF"))
        self.assertIn("LTD", name)

    async def test_refuses_what_a_bank_would_reject(self):
        with self.assertRaises(NachaError):
            self._build([])
        with self.assertRaises(NachaError):
            self._build([NachaEntry("12345", "1", "Checking", 1, "x")])
        with self.assertRaises(NachaError):
            self._build([NachaEntry(FED_BOSTON, "1" * 18, "Checking", 1, "x")])
        with self.assertRaises(NachaError):
            self._build([NachaEntry(FED_BOSTON, "1", "Checking", 0, "x")])

    async def test_banking_days_skip_weekends(self):
        friday = date(2026, 11, 27)
        self.assertEqual(add_banking_days(friday, 3), date(2026, 12, 2))


class AchTestBase(PaymentTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        BankAccount = get_model("BankAccount")
        cls.usa = await get_model("Country").filter(code="USA").first()
        cls.ach = await get_model("PaymentMethod").filter(code="ach_nacha").get()
        await cls.company.update(tax_number="12-3456789")
        cls.company_bank = await BankAccount.create(
            bank_name="JPMorgan Chase", routing_number=CHASE_NY, account_number="000123456789",
            account_holder="Payment Test Company", company=cls.company.id, bank_country=cls.usa.id,
        )
        await cls.bank_journal.update(bank_account=cls.company_bank.id, outbound_payment_method=cls.ach.id)
        cls.vendor_bank = await BankAccount.create(
            bank_name="Wells Fargo", routing_number=WELLS_CA, account_number="7788990011",
            contact=cls.vendor.id, bank_country=cls.usa.id,
        )

    async def _pay(self, bill):
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": bill.id, "amount": bill.total_due, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.usd.id, "invoice_number": bill.number,
            "amount_due": bill.total_due, "invoice_total": bill.total_amount,
        })
        await wizard.action_confirm()
        return await get_model("Payment").filter(contact=self.vendor.id, state="Posted").last()

    async def _batch(self):
        return await get_model("PaymentBatch").create(
            payment_method=self.ach.id, journal=self.bank_journal.id, company=self.company.id,
            execution_date=date(2026, 11, 27),
        )

    async def _file_text(self, batch):
        batch = await get_model("PaymentBatch").filter(id=batch.id).first()
        from fullfinity.engine.filestore import backend
        attachment = await get_model("Attachment").filter(id=batch.file).first()
        return (await backend().get(attachment.filepath)).decode("ascii")


class TestAchFlow(AchTestBase):
    async def test_bill_paid_by_ach_end_to_end(self):
        bill = await self._create_posted_bill(total_line_amount=500.0)
        payment = await self._pay(bill)
        self.assertEqual(payment.payment_method_id, self.ach.id, "the journal's method applies")
        self.assertEqual(payment.bank_account_id, self.vendor_bank.id, "the vendor's one account applies")

        batch = await self._batch()
        self.assertEqual(batch.currency_id, self.usd.id, "ACH batches are in US dollars")
        await batch.action_collect_payments()
        await batch.action_generate()

        batch = await get_model("PaymentBatch").filter(id=batch.id).first()
        self.assertEqual(batch.state, "Generated")
        payment = await get_model("Payment").filter(id=payment.id).first()
        self.assertEqual(len(payment.ach_trace_number), 15)

        text = await self._file_text(batch)
        entry = next(r for r in _records(text) if r.startswith("6"))
        self.assertEqual(entry[3:12], WELLS_CA)
        self.assertEqual(entry[12:29].rstrip(), "7788990011")
        self.assertEqual(int(entry[29:39]), round(payment.total_amount * 100))
        self.assertEqual(entry[79:94], payment.ach_trace_number)
        addenda = next(r for r in _records(text) if r.startswith("7"))
        self.assertIn(bill.number.upper(), addenda, "the remittance names the bill paid")
        header = _records(text)[0]
        self.assertEqual(header[13:23], "1123456789", "immediate origin falls back to 1 + EIN")

    async def test_returned_payment_reopens_the_bill_and_fails_the_account(self):
        bill = await self._create_posted_bill(total_line_amount=250.0)
        payment = await self._pay(bill)
        batch = await self._batch()
        await batch.action_collect_payments()
        await batch.action_generate()

        wizard = await get_model("AchReturnWizard").new({"payment": payment.id, "reason": "R03 No Account / Unable to Locate Account"})
        await wizard.action_apply()

        payment = await get_model("Payment").filter(id=payment.id).first()
        self.assertEqual(payment.state, "Cancelled")
        self.assertEqual(payment.ach_return, "R03 No Account / Unable to Locate Account")
        bill = await get_model("FinancialDocument").filter(id=bill.id).first()
        self.assertNotEqual(bill.payment_status, "Paid")
        account = await get_model("BankAccount").filter(id=self.vendor_bank.id).first()
        self.assertEqual(account.ach_prenote_status, "Failed")

        # Paying the vendor again is refused until the account is corrected.
        bill2 = await self._create_posted_bill(total_line_amount=40.0)
        await self._pay(bill2)
        batch2 = await self._batch()
        result = await batch2.action_collect_payments()
        self.assertEqual(result["color"], "orange")
        batch2 = await get_model("PaymentBatch").filter(id=batch2.id).first()
        self.assertEqual(batch2.payment_count, 0)

        await account.update(account_number="7788990012")
        account = await get_model("BankAccount").filter(id=self.vendor_bank.id).first()
        self.assertEqual(account.ach_prenote_status, "Not Sent", "corrected details clear the failure")
        await batch2.action_collect_payments()
        batch2 = await get_model("PaymentBatch").filter(id=batch2.id).first()
        self.assertEqual(batch2.payment_count, 1)

    async def test_soft_return_leaves_the_account_usable(self):
        bill = await self._create_posted_bill(total_line_amount=60.0)
        payment = await self._pay(bill)
        batch = await self._batch()
        await batch.action_collect_payments()
        await batch.action_generate()
        wizard = await get_model("AchReturnWizard").new({"payment": payment.id, "reason": "R23 Credit Entry Refused by Receiver"})
        await wizard.action_apply()
        account = await get_model("BankAccount").filter(id=self.vendor_bank.id).first()
        self.assertEqual(account.ach_prenote_status, "Not Sent")

    async def test_untouched_masked_number_keeps_the_account(self):
        await self.vendor_bank.update(ach_prenote_status="Verified")
        await self.vendor_bank.update(account_number="••••••••", bank_name="Wells Fargo Bank")
        account = await get_model("BankAccount").filter(id=self.vendor_bank.id).first()
        self.assertEqual(account.account_number, "7788990011")
        self.assertEqual(account.account_last4, "0011")
        self.assertEqual(account.ach_prenote_status, "Verified")
        self.assertEqual(account.name, "Wells Fargo Bank •••• 0011")

    async def test_us_routing_number_is_checked(self):
        with self.assertRaises(ValidationError):
            await get_model("BankAccount").create(
                routing_number="021000022", account_number="1", contact=self.vendor.id, bank_country=self.usa.id,
            )

    async def test_missing_origin_is_named(self):
        await self.company.update(tax_number=None)
        try:
            bill = await self._create_posted_bill(total_line_amount=10.0)
            await self._pay(bill)
            batch = await self._batch()
            await batch.action_collect_payments()
            with self.assertRaises(UserError):
                await batch.action_generate()
        finally:
            await self.company.update(tax_number="12-3456789")


class TestAchAsBookkeeper(AchTestBase):
    """The ACH flow as a real bookkeeper — ACL and the posted-payment freeze ON."""

    async def _as_bookkeeper(self):
        user = await self.role_user("invoicing_bookkeeper", email="ach_bookkeeper@test.fullfinity")
        await user.update(default_company=self.company.id, allowed_companies=[["link", [self.company.id]]])
        return self.act_as_role("invoicing_bookkeeper", email="ach_bookkeeper@test.fullfinity")

    async def test_bookkeeper_sends_and_records_a_return(self):
        bill = await self._create_posted_bill(total_line_amount=80.0)
        payment = await self._pay(bill)
        async with await self._as_bookkeeper():
            batch = await self._batch()
            await batch.action_collect_prenotes()
            await batch.action_collect_payments()
            await batch.action_generate()
            wizard = await get_model("AchReturnWizard").new({"payment": payment.id, "reason": "R02 Account Closed"})
            await wizard.action_apply()
        payment = await get_model("Payment").filter(id=payment.id).first()
        self.assertEqual(payment.state, "Cancelled")

    async def test_person_vendor_is_paid_in_a_ppd_batch(self):
        await self.vendor.update(entity_type="Person")
        try:
            bill = await self._create_posted_bill(total_line_amount=33.0)
            await self._pay(bill)
            batch = await self._batch()
            await batch.action_collect_payments()
            await batch.action_generate()
            header = next(r for r in _records(await self._file_text(batch)) if r.startswith("5"))
            self.assertEqual(header[50:53], "PPD")
        finally:
            await self.vendor.update(entity_type="Company")


class TestAchPrenotes(AchTestBase):
    async def test_required_prenote_holds_payment_until_verified(self):
        await self.bank_journal.update(nacha_require_prenote=True)
        bill = await self._create_posted_bill(total_line_amount=75.0)
        payment = await self._pay(bill)

        batch = await self._batch()
        result = await batch.action_collect_payments()
        self.assertEqual(result["color"], "orange", "the unproven account is reported, not silently skipped")
        await batch.action_collect_prenotes()
        batch = await get_model("PaymentBatch").filter(id=batch.id).prefetch_related("prenote_accounts").first()
        self.assertIn(self.vendor_bank.id, [a.id for a in batch.prenote_accounts])
        await batch.action_generate()

        text = await self._file_text(batch)
        entry = next(r for r in _records(text) if r.startswith("6") and r[3:12] == WELLS_CA)
        self.assertEqual(entry[1:3], "23", "a checking prenote")
        account = await get_model("BankAccount").filter(id=self.vendor_bank.id).first()
        self.assertEqual(account.ach_prenote_status, "Pending")

        # Three banking days later, unreturned, the account is proven.
        await account.update(ach_prenote_date=date.today() - timedelta(days=7))
        await get_model("BankAccount").cron_verify_ach_prenotes()
        account = await get_model("BankAccount").filter(id=self.vendor_bank.id).first()
        self.assertEqual(account.ach_prenote_status, "Verified")

        batch2 = await self._batch()
        await batch2.action_collect_payments()
        batch2 = await get_model("PaymentBatch").filter(id=batch2.id).prefetch_related("payments").first()
        self.assertEqual([p.id for p in batch2.payments], [payment.id])

    async def test_returned_prenote_fails_the_account(self):
        await self.vendor_bank.update(ach_prenote_status="Pending", ach_prenote_date=date.today())
        wizard = await get_model("AchReturnWizard").new({
            "bank_account": self.vendor_bank.id, "reason": "R04 Invalid Account Number",
        })
        await wizard.action_apply()
        account = await get_model("BankAccount").filter(id=self.vendor_bank.id).first()
        self.assertEqual(account.ach_prenote_status, "Failed")
        self.assertEqual(account.ach_failure, "R04 Invalid Account Number")

    async def test_generated_file_bytes_are_ascii_crlf(self):
        bill = await self._create_posted_bill(total_line_amount=12.0)
        await self._pay(bill)
        batch = await self._batch()
        await batch.action_collect_payments()
        await batch.action_generate()
        text = await self._file_text(batch)
        self.assertTrue(text.endswith("\r\n"))
        self.assertTrue(all(len(r) == 94 for r in _records(text)))
