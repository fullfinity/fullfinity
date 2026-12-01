# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_user_company, UserError, ValidationError
from fullfinity.enterprise.accounting.models._bank_codes import iban_is_valid, normalize_iban
from fullfinity.enterprise.accounting_sepa.models._pain001 import build_pain001

# Known-valid IBANs (real check digits).
IBAN_DE = "DE89370400440532013000"
IBAN_FR = "FR1420041010050500013M02606"


class TestIbanValidation(TestCase):
    async def test_valid(self):
        self.assertTrue(iban_is_valid(IBAN_DE))
        self.assertTrue(iban_is_valid("de89 3704 0044 0532 0130 00"))  # spaces + lowercase
        self.assertTrue(iban_is_valid(IBAN_FR))

    async def test_invalid(self):
        self.assertFalse(iban_is_valid("DE89370400440532013001"))  # bad checksum
        self.assertFalse(iban_is_valid("XX12"))  # too short
        self.assertFalse(iban_is_valid("1234567890123456"))  # no country letters

    async def test_normalize(self):
        self.assertEqual(normalize_iban("de89 3704 0044 0532 0130 00"), IBAN_DE)


class TestBankAccount(TestCase):
    async def test_create_normalizes(self):
        BankAccount = get_model("BankAccount")
        ba = await BankAccount.create(iban="de89 3704 0044 0532 0130 00", bic="deutdeff")
        self.assertEqual(ba.iban, IBAN_DE)
        self.assertEqual(ba.bic, "DEUTDEFF")

    async def test_invalid_iban_rejected(self):
        BankAccount = get_model("BankAccount")
        with self.assertRaises(ValidationError):
            await BankAccount.create(iban="DE89370400440532013001")

    async def test_bad_bic_length_rejected(self):
        BankAccount = get_model("BankAccount")
        with self.assertRaises(ValidationError):
            await BankAccount.create(iban=IBAN_DE, bic="ABC")  # not 8 or 11


class TestPain001Builder(TestCase):
    async def test_structure(self):
        xml = build_pain001(
            msg_id="MSG-1",
            created_iso="2026-07-17T10:00:00",
            execution_date=date(2026, 7, 20),
            debtor_name="Acme GmbH",
            debtor_iban=IBAN_DE,
            debtor_bic="DEUTDEFF",
            payments=[
                {
                    "end_to_end_id": "PMT1",
                    "amount": 150.50,
                    "creditor_name": "Vendor A",
                    "creditor_iban": IBAN_FR,
                    "creditor_bic": None,
                    "remittance": "INV-100",
                }
            ],
            currency="EUR",
        )
        self.assertIn("pain.001.001.03", xml)
        self.assertIn(IBAN_DE, xml)
        self.assertIn(IBAN_FR, xml)
        self.assertIn("PMT1", xml)
        self.assertIn("150.50", xml)
        self.assertIn("NOTPROVIDED", xml)  # creditor had no BIC
        self.assertIn("SEPA", xml)
        self.assertIn('Ccy="EUR"', xml)


class SepaBatchTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        BankAccount = get_model("BankAccount")
        Contact = get_model("Contact")

        sfx = str(uuid.uuid4())[:6]
        # EUR ships seeded but inactive (currencies are opt-in) — fetch it including archived
        # and enable it for the test.
        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        if cls.eur:
            if not cls.eur.active:
                await cls.eur.update(active=True)
        else:
            cls.eur = await Currency.create(name="EUR", symbol="€", active=True)
        cls.company = await Company.create(name=f"SEPA Co {sfx}", currency=cls.eur.id)
        cls.cash = await Account.create(name="Bank", code=f"10-{sfx}", type="Bank and Cash")
        cls.seq = await Sequence.create(identifier=f"sepa_pay_{sfx}", prefix="PAY-", size=4, next_number=1)

        cls.debtor_ba = await BankAccount.create(
            iban=IBAN_DE, bic="DEUTDEFF", account_holder="SEPA Co", company=cls.company.id
        )
        cls.sepa = await get_model("PaymentMethod").filter(code="sepa_ct").get()
        cls.journal = await Journal.create(
            name=f"Bank {sfx}", type="Bank", default_account=cls.cash.id, company=cls.company.id,
            currency=cls.eur.id, numbering_sequence=cls.seq.id, bank_account=cls.debtor_ba.id,
            outbound_payment_method=cls.sepa.id,
        )
        cls.vendor = await Contact.create(name=f"Vendor {sfx}", is_vendor=True, company=cls.company.id)
        cls.vendor_ba = await BankAccount.create(
            iban=IBAN_FR, account_holder="Vendor", contact=cls.vendor.id, company=cls.company.id
        )

    async def _payment(self, amount=100.0):
        Payment = get_model("Payment")
        return await Payment.create(
            type="Send", state="Posted", date=date(2026, 7, 17), contact=self.vendor.id,
            journal=self.journal.id, company=self.company.id, currency=self.eur.id,
            total_amount=amount, bank_account=self.vendor_ba.id, memo="INV-test",
        )

    async def _batch(self, **kw):
        PaymentBatch = get_model("PaymentBatch")
        defaults = dict(
            name="B1", payment_method=self.sepa.id, journal=self.journal.id, execution_date=date(2026, 7, 20),
            company=self.company.id, currency=self.eur.id,
        )
        defaults.update(kw)
        return await PaymentBatch.create(**defaults)


class TestSepaBatch(SepaBatchTestBase):
    async def test_collect_and_generate(self):
        await self._payment(150.50)
        await self._payment(200.00)
        PaymentBatch = get_model("PaymentBatch")
        batch = await self._batch()
        await batch.action_collect_payments()

        batch = await PaymentBatch.filter(id=batch.id).prefetch_related("payments").first()
        self.assertEqual(len(batch.payments), 2)
        self.assertAlmostEqual(batch.total_amount, 350.50, places=2)

        await batch.action_generate()
        batch = await PaymentBatch.filter(id=batch.id).first()
        self.assertEqual(batch.state, "Generated")
        self.assertIsNotNone(batch.file)  # attachment id set → downloadable
        self.assertIsNotNone(batch.generated_date)

    async def test_collect_ignores_unposted_and_no_iban(self):
        Payment = get_model("Payment")
        await self._payment(100.0)  # eligible
        await Payment.create(  # draft → ignored
            type="Send", state="Draft", date=date(2026, 7, 17), contact=self.vendor.id,
            journal=self.journal.id, company=self.company.id, currency=self.eur.id,
            total_amount=99.0, bank_account=self.vendor_ba.id,
        )
        no_account = await Payment.create(  # posted but no recipient IBAN → left out, and said so
            type="Send", state="Posted", date=date(2026, 7, 17), contact=self.vendor.id,
            journal=self.journal.id, company=self.company.id, currency=self.eur.id, total_amount=88.0,
        )
        await no_account.update(bank_account=None)
        batch = await self._batch()
        result = await batch.action_collect_payments()
        self.assertEqual(result["color"], "orange")  # the skipped payment is reported
        PaymentBatch = get_model("PaymentBatch")
        batch = await PaymentBatch.filter(id=batch.id).prefetch_related("payments").first()
        self.assertEqual(len(batch.payments), 1)

    async def test_generate_without_debtor_iban_rejected(self):
        Journal = get_model("Journal")
        seq2 = await get_model("Sequence").create(identifier=f"sepa_nobank_{uuid.uuid4().hex[:6]}", prefix="X-", size=4)
        j = await Journal.create(
            name="NoBankAcct", type="Bank", default_account=self.cash.id, company=self.company.id,
            currency=self.eur.id, numbering_sequence=seq2.id,
        )
        batch = await self._batch(name="B2", journal=j.id)
        p = await self._payment(100.0)
        await get_model("Payment").update([p], payment_batch=batch.id)
        with self.assertRaises(UserError):
            await batch.action_generate()


class TestSepaBatchAsBookkeeper(SepaBatchTestBase):
    """The batch flow as a real bookkeeper — ACL and the posted-payment freeze ON. The
    ambient test elevation hid that collecting wrote `sepa_batch` onto POSTED payments,
    which the payment's freeze refused for every real user."""

    async def _as_bookkeeper(self):
        user = await self.role_user("invoicing_bookkeeper", email="sepa_bookkeeper@test.fullfinity")
        await user.update(default_company=self.company.id, allowed_companies=[["link", [self.company.id]]])
        return self.act_as_role("invoicing_bookkeeper", email="sepa_bookkeeper@test.fullfinity")

    async def test_collect_posted_payments(self):
        await self._payment(150.50)
        await self._payment(200.00)
        batch = await self._batch(name="BK1")
        async with await self._as_bookkeeper():
            await batch.action_collect_payments()
        batch = await get_model("PaymentBatch").filter(id=batch.id).prefetch_related("payments").first()
        self.assertEqual(len(batch.payments), 2)
        self.assertAlmostEqual(batch.total_amount, 350.50, places=2)

    async def test_recipient_account_settable_after_posting(self):
        Payment = get_model("Payment")
        p = await Payment.create(
            type="Send", state="Posted", date=date(2026, 7, 17), contact=self.vendor.id,
            journal=self.journal.id, company=self.company.id, currency=self.eur.id, total_amount=10.0,
        )
        async with await self._as_bookkeeper():
            await p.update(bank_account=self.vendor_ba.id)
            # The amount stays frozen on a posted payment.
            with self.assertRaises(UserError):
                await p.update(total_amount=11.0)
        p = await Payment.filter(id=p.id).first()
        self.assertEqual(p.bank_account_id, self.vendor_ba.id)

    async def test_generated_batch_keeps_its_payments(self):
        p = await self._payment(100.0)
        batch = await self._batch(name="BK2")
        await batch.action_collect_payments()
        await batch.action_generate()
        async with await self._as_bookkeeper():
            with self.assertRaises(UserError):
                await p.update(payment_batch=None)


class TestSepaBatchCurrency(SepaBatchTestBase):
    async def test_defaults_to_eur_not_the_company_currency(self):
        # The acting user's company is not a EUR one; the old default took ITS currency, so
        # the batch could never generate and the currency field was hidden.
        company = await get_user_company(self.env.user)
        await company.fetch_related("currency")
        self.assertNotEqual(company.currency.name, "EUR")
        batch = await get_model("PaymentBatch").create(
            name="EURDEF", payment_method=self.sepa.id, journal=self.journal.id, company=self.company.id,
        )
        self.assertEqual(batch.currency_id, self.eur.id)

    async def test_non_eur_batch_refused(self):
        usd = await get_model("Currency").filter(name="USD").include_archived().first()
        batch = await self._batch(name="USDB", currency=usd.id)
        await self._payment(10.0)
        with self.assertRaises(UserError):
            await batch.action_generate()


class TestSepaDefaults(SepaBatchTestBase):
    async def test_vendor_payment_takes_method_and_account(self):
        """A vendor payment from a journal that pays by SEPA, to a vendor with one account,
        needs nothing set by hand to be collected."""
        p = await get_model("Payment").create(
            type="Send", state="Posted", date=date(2026, 7, 17), contact=self.vendor.id,
            journal=self.journal.id, company=self.company.id, currency=self.eur.id, total_amount=5.0,
        )
        self.assertEqual(p.payment_method_id, self.sepa.id)
        self.assertEqual(p.bank_account_id, self.vendor_ba.id)

    async def test_vendor_preference_beats_the_journal(self):
        Method = get_model("PaymentMethod")
        other = await Method.create(name="Other File", code=f"other_{uuid.uuid4().hex[:6]}", kind="Bank File")
        await self.vendor.update(vendor_payment_method=other.id)
        try:
            p = await get_model("Payment").create(
                type="Send", date=date(2026, 7, 17), contact=self.vendor.id,
                journal=self.journal.id, company=self.company.id, currency=self.eur.id, total_amount=5.0,
            )
            self.assertEqual(p.payment_method_id, other.id)
        finally:
            await self.vendor.update(vendor_payment_method=None)

    async def test_batch_without_its_scheme_module_refuses_to_generate(self):
        """A method no installed module writes files for fails loudly, not with an empty file."""
        from fullfinity.engine.base import ConfigurationError
        other = await get_model("PaymentMethod").create(
            name="Unknown", code=f"unknown_{uuid.uuid4().hex[:6]}", kind="Bank File",
        )
        batch = await self._batch(name="UNK", payment_method=other.id)
        p = await self._payment(10.0)
        await get_model("Payment").update([p], payment_batch=batch.id, payment_method=other.id)
        with self.assertRaises(ConfigurationError):
            await batch.action_generate()


class TestSepaMigration(SepaBatchTestBase):
    """Fixture for the `carry_sepa_batches_to_payment_methods` ledger entry: what a database
    upgraded from SEPA-only batches holds once the rename entries have run."""

    async def test_fills_methods_and_refiles_attachments(self):
        from fullfinity.enterprise.accounting_sepa.migrations import carry_sepa_batches_to_payment_methods
        conn = self.env.conn
        batch = await self._batch(name="MIG")
        in_batch = await self._payment(10.0)
        loose = await self._payment(20.0)
        await get_model("Payment").update([in_batch], payment_batch=batch.id)
        attachment = await get_model("Attachment").create(
            name="sepa_old.xml", model="SepaBatch", field="sepa_file", record=batch.id,
        )
        # Before the upgrade neither the batch nor the payments carried a method.
        await conn.execute("UPDATE payment SET payment_method_id = NULL WHERE id = ANY($1::int[])",
                           [in_batch.id, loose.id])
        await self.execute_ddl("ALTER TABLE paymentbatch ALTER COLUMN payment_method_id DROP NOT NULL")
        await conn.execute("UPDATE paymentbatch SET payment_method_id = NULL WHERE id = $1", batch.id)

        await carry_sepa_batches_to_payment_methods(self.env)
        await carry_sepa_batches_to_payment_methods(self.env)  # idempotent

        method_ids = {r["id"]: r["payment_method_id"] for r in await conn.fetch(
            "SELECT id, payment_method_id FROM payment WHERE id = ANY($1::int[])", [in_batch.id, loose.id])}
        self.assertEqual(method_ids[in_batch.id], self.sepa.id)
        # An unbatched euro vendor payment to an IBAN was SEPA-eligible before; it still is.
        self.assertEqual(method_ids[loose.id], self.sepa.id)
        self.assertEqual(
            await conn.fetchval("SELECT payment_method_id FROM paymentbatch WHERE id = $1", batch.id),
            self.sepa.id,
        )
        row = await conn.fetchrow("SELECT model, field FROM attachment WHERE id = $1", attachment.id)
        self.assertEqual((row["model"], row["field"]), ("PaymentBatch", "file"))
