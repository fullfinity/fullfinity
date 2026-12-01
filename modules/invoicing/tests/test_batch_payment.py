# SPDX-License-Identifier: Apache-2.0
"""
Tests for BatchPaymentWizard — settling several documents of one contact with a single
payment, including credit-note netting, partial payment, vendor bills, and the guards
that reject invalid selections.
"""

from fullfinity.engine.base import get_model, UserError
from datetime import date, timedelta

from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class TestBatchPayment(PaymentTestBase):
    @classmethod
    async def _create_posted_credit_note(cls, total_line_amount=200.0, contact=None):
        """Helper: create and post a customer credit note with one line."""
        FinancialDocument = get_model("FinancialDocument")
        cn = await FinancialDocument.create(
            type="Credit Note",
            contact=(contact or cls.customer).id,
            journal=cls.sale_journal.id,
            company=cls.company.id,
            currency=cls.usd.id,
            date=date.today(),
            due_date=date.today(),
        )
        await cn.update(
            lines=[["create", {
                "description": "Return",
                "quantity": 1.0,
                "unit_price": total_line_amount,
                "account": cls.income_account.id,
            }]]
        )
        await cn.post()
        return await FinancialDocument.filter(id=cn.id).first()

    async def _run_batch(self, doc_ids, allocations=None):
        """Open + confirm the batch wizard over the given documents, as the list action does.

        `allocations` optionally overrides the per-document allocation (keyed by document
        id); anything omitted defaults to the document's full open amount.
        """
        BatchPaymentWizard = get_model("BatchPaymentWizard")
        info = await BatchPaymentWizard.analyze(doc_ids)
        is_receive = info["payment_type"] == "Receive"

        line_dicts = []
        for d in info["docs"]:
            open_signed = info["open_by_doc"][d.id]
            magnitude = abs(open_signed)
            alloc = magnitude if not allocations or d.id not in allocations else allocations[d.id]
            line_dicts.append({
                "financial_document": d.id,
                "document_number": d.number or "",
                "document_type": d.type,
                "due_date": d.due_date,
                "open_amount": magnitude,
                "allocation": alloc,
                "reduces": (open_signed > 0) != is_receive,
                "currency": self.usd.id,
            })

        wizard = await BatchPaymentWizard.new({
            "date": date.today(),
            "journal": self.bank_journal.id,
            "currency": self.usd.id,
            "lines": line_dicts,
        }, ctx={"active_ids": doc_ids, "active_model": "FinancialDocument"})
        return await wizard.action_confirm()

    async def test_one_payment_settles_multiple_invoices(self):
        FinancialDocument = get_model("FinancialDocument")
        inv1 = await self._create_posted_invoice(total_line_amount=1000.0)
        inv2 = await self._create_posted_invoice(total_line_amount=500.0)
        net = (inv1.total_due or 0) + (inv2.total_due or 0)

        result = await self._run_batch([inv1.id, inv2.id])
        self.assertEqual(result["type"], "close")

        inv1 = await FinancialDocument.filter(id=inv1.id).first()
        inv2 = await FinancialDocument.filter(id=inv2.id).first()
        self.assertAlmostEqual(inv1.total_due, 0.0, places=2)
        self.assertAlmostEqual(inv2.total_due, 0.0, places=2)
        self.assertEqual(inv1.payment_status, "Paid")
        self.assertEqual(inv2.payment_status, "Paid")

        # Exactly one payment was created for the whole net.
        Payment = get_model("Payment")
        payments = await Payment.filter(contact=self.customer.id).all()
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].type, "Receive")
        self.assertAlmostEqual(payments[0].total_amount, net, places=2)

    async def test_a_billing_user_settles_invoices_in_one_payment(self):
        """As a billing user, not the administrator the rest of this file runs as: the
        matching of payment to documents is a ledger posting they hold no rights to, and
        it used to be written as them — "not allowed to create Reconciliation"."""
        FinancialDocument = get_model("FinancialDocument")
        inv1 = await self._create_posted_invoice(total_line_amount=300.0)
        inv2 = await self._create_posted_invoice(total_line_amount=200.0)
        user = await self.role_user("invoicing_user")
        await user.update(default_company=self.company.id)

        async with self.act_as_role("invoicing_user"):
            await self._run_batch([inv1.id, inv2.id])

        for inv in (inv1, inv2):
            inv = await FinancialDocument.filter(id=inv.id).first()
            self.assertEqual(inv.payment_status, "Paid")

    async def test_credit_note_is_netted_against_invoices(self):
        FinancialDocument = get_model("FinancialDocument")
        inv = await self._create_posted_invoice(total_line_amount=1000.0)  # 1100 due (with 10% tax)
        cn = await self._create_posted_credit_note(total_line_amount=200.0)  # 220 credit
        gross = inv.total_due or 0
        credit = cn.total_due or 0
        expected_cash = gross - credit

        BatchPaymentWizard = get_model("BatchPaymentWizard")
        info = await BatchPaymentWizard.analyze([inv.id, cn.id])
        self.assertAlmostEqual(info["net"], expected_cash, places=2)

        await self._run_batch([inv.id, cn.id])

        inv = await FinancialDocument.filter(id=inv.id).first()
        cn = await FinancialDocument.filter(id=cn.id).first()
        # Both are fully settled: invoice by credit note + cash, credit note by the invoice.
        self.assertAlmostEqual(inv.total_due, 0.0, places=2)
        self.assertAlmostEqual(cn.total_due, 0.0, places=2)

        Payment = get_model("Payment")
        payments = await Payment.filter(contact=self.customer.id).all()
        self.assertEqual(len(payments), 1)
        self.assertAlmostEqual(payments[0].total_amount, expected_cash, places=2)

    async def test_partial_batch_leaves_balance_open(self):
        FinancialDocument = get_model("FinancialDocument")
        inv1 = await self._create_posted_invoice(total_line_amount=1000.0)
        inv2 = await self._create_posted_invoice(total_line_amount=1000.0)

        # Allocate the full amount to inv1 only; inv2 stays entirely open.
        await self._run_batch([inv1.id, inv2.id], allocations={inv1.id: inv1.total_due, inv2.id: 0.0})

        inv1 = await FinancialDocument.filter(id=inv1.id).first()
        inv2 = await FinancialDocument.filter(id=inv2.id).first()
        self.assertAlmostEqual(inv1.total_due, 0.0, places=2)
        self.assertEqual(inv1.payment_status, "Paid")
        self.assertAlmostEqual(inv2.total_due, inv2.total_amount, places=2)
        self.assertEqual(inv2.payment_status, "Unpaid")

    async def test_specific_amount_allocated_per_invoice(self):
        FinancialDocument = get_model("FinancialDocument")
        inv1 = await self._create_posted_invoice(total_line_amount=1000.0)  # 1100 due
        inv2 = await self._create_posted_invoice(total_line_amount=1000.0)  # 1100 due
        part1, part2 = 600.0, 400.0

        result = await self._run_batch([inv1.id, inv2.id], allocations={inv1.id: part1, inv2.id: part2})
        self.assertEqual(result["type"], "close")

        inv1 = await FinancialDocument.filter(id=inv1.id).first()
        inv2 = await FinancialDocument.filter(id=inv2.id).first()
        self.assertAlmostEqual(inv1.total_due, 1100.0 - part1, places=2)
        self.assertAlmostEqual(inv2.total_due, 1100.0 - part2, places=2)

        # One payment for exactly the allocated total.
        Payment = get_model("Payment")
        payments = await Payment.filter(contact=self.customer.id).all()
        self.assertEqual(len(payments), 1)
        self.assertAlmostEqual(payments[0].total_amount, part1 + part2, places=2)

    async def test_grid_rows_distinct_and_carry_currency(self):
        """Serialized grid rows must be distinct per document and carry currency rounding."""
        from fullfinity.engine.utils import serialize
        inv1 = await self._create_posted_invoice(total_line_amount=1000.0)
        inv2 = await self._create_posted_invoice(total_line_amount=333.0)

        BatchPaymentWizard = get_model("BatchPaymentWizard")
        defaults = await BatchPaymentWizard._default_get({"active_ids": [inv1.id, inv2.id]})
        data = await serialize(defaults)
        lines = data["lines"]

        self.assertEqual(len(lines), 2)
        numbers = {l["document_number"] for l in lines}
        opens = {round(l["open_amount"], 2) for l in lines}
        ids = [l.get("id") for l in lines]
        self.assertEqual(len(set(ids)), 2, f"row ids not distinct (grid rows would collide): {ids}")
        self.assertEqual(len(numbers), 2, f"row numbers not distinct: {[l['document_number'] for l in lines]}")
        self.assertEqual(len(opens), 2, f"row amounts not distinct: {[l['open_amount'] for l in lines]}")
        cur = lines[0].get("currency")
        self.assertIsInstance(cur, dict, f"currency not an object: {cur}")
        self.assertIn("rounding", cur)
        self.assertIn("symbol", cur)

    async def test_payment_wizards_open_on_the_resolved_journal_record(self):
        """Both payment wizards open on the journal the Payment form would use —
        `Journal.resolve_default` — handed over as a RECORD. They used to run their own
        unordered "first Bank/Cash journal" query and set a bare id, which the form
        draws as a nameless stub."""
        inv = await self._create_posted_invoice(total_line_amount=100.0)
        expected = await get_model("Journal").resolve_default(self.company.id, ["Bank", "Cash"])
        self.assertIsNotNone(expected)

        record_defaults = await get_model("RecordPaymentWizard")._default_get(
            {"active_id": inv.id, "active_model": "FinancialDocument"}
        )
        batch_defaults = await get_model("BatchPaymentWizard")._default_get({"active_ids": [inv.id]})
        for defaults in (record_defaults, batch_defaults):
            journal = defaults["journal"]
            self.assertFalse(isinstance(journal, int), "journal default is a bare id")
            self.assertEqual(journal.id, expected.id)

    async def test_confirm_with_partial_journal_from_form(self):
        """Reproduce the live submit shape: journal arrives as a partial {id, display_name}
        (no numbering_sequence), plus line command-arrays — confirm must still generate a
        sequence number and settle the invoice."""
        FinancialDocument = get_model("FinancialDocument")
        BatchPaymentWizard = get_model("BatchPaymentWizard")
        inv = await self._create_posted_invoice(total_line_amount=1000.0)
        due = inv.total_due

        wizard = await BatchPaymentWizard.new({
            "date": date.today(),
            "journal": {
                "id": self.bank_journal.id,
                "display_name": "Bank Journal - PayTest",
                "numbering_sequence": {"id": self.bank_sequence.id, "display_name": "PAY-BNK/"},
            },
            "currency": {"id": self.usd.id},
            "lines": [["create", {
                "financial_document": inv.id,
                "document_number": inv.number,
                "due_date": inv.due_date,
                "open_amount": due,
                "allocation": due,
                "reduces": False,
                "currency": self.usd.id,
            }]],
        }, ctx={"active_ids": [inv.id], "active_model": "FinancialDocument"})
        await wizard.action_confirm()

        inv = await FinancialDocument.filter(id=inv.id).first()
        self.assertAlmostEqual(inv.total_due, 0.0, places=2)
        self.assertEqual(inv.payment_status, "Paid")

    async def test_rejects_over_allocation(self):
        inv = await self._create_posted_invoice(total_line_amount=1000.0)  # 1100 due
        with self.assertRaises(UserError):
            await self._run_batch([inv.id], allocations={inv.id: 5000.0})

    async def test_vendor_bills_batch(self):
        FinancialDocument = get_model("FinancialDocument")
        bill1 = await self._create_posted_bill(total_line_amount=300.0)
        bill2 = await self._create_posted_bill(total_line_amount=200.0)

        BatchPaymentWizard = get_model("BatchPaymentWizard")
        info = await BatchPaymentWizard.analyze([bill1.id, bill2.id])
        self.assertEqual(info["payment_type"], "Send")

        await self._run_batch([bill1.id, bill2.id])

        bill1 = await FinancialDocument.filter(id=bill1.id).first()
        bill2 = await FinancialDocument.filter(id=bill2.id).first()
        self.assertAlmostEqual(bill1.total_due, 0.0, places=2)
        self.assertAlmostEqual(bill2.total_due, 0.0, places=2)

        Payment = get_model("Payment")
        payment = await Payment.filter(contact=self.vendor.id).first()
        self.assertEqual(payment.type, "Send")

    async def test_rejects_mixed_contacts(self):
        inv1 = await self._create_posted_invoice(total_line_amount=100.0, contact=self.customer)
        other = get_model("Contact")
        cust2 = await other.create(name="Second Customer", is_customer=True)
        inv2 = await self._create_posted_invoice(total_line_amount=100.0, contact=cust2)

        BatchPaymentWizard = get_model("BatchPaymentWizard")
        with self.assertRaises(UserError):
            await BatchPaymentWizard.analyze([inv1.id, inv2.id])

    async def test_rejects_non_posted(self):
        FinancialDocument = get_model("FinancialDocument")
        posted = await self._create_posted_invoice(total_line_amount=100.0)
        draft = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        BatchPaymentWizard = get_model("BatchPaymentWizard")
        with self.assertRaises(UserError):
            await BatchPaymentWizard.analyze([posted.id, draft.id])

    async def test_rejects_foreign_currency(self):
        inv = await self._create_posted_invoice(total_line_amount=100.0, currency=self.eur)
        BatchPaymentWizard = get_model("BatchPaymentWizard")
        with self.assertRaises(UserError):
            await BatchPaymentWizard.analyze([inv.id])

    async def test_list_action_opens_one_wizard_over_the_whole_selection(self):
        """The list button, driven the way the client drives it.

        Every test above calls the wizard directly, which is why the action itself was
        never covered: it is declared over the recordset, so the endpoint must hand it the
        whole selection in ONE call. Dispatched per record instead, it opened a wizard
        holding a single document — the failure the `active_ids[-1]` no-op guard existed
        to work around, and which this pins so it cannot come back.
        """
        from types import SimpleNamespace

        from fullfinity.engine.api.api import execute_method

        first = await self._create_posted_invoice(total_line_amount=100.0)
        second = await self._create_posted_invoice(total_line_amount=250.0)
        doc_ids = [first.id, second.id]

        class _Req:
            url = SimpleNamespace(path="/api/execute")

            async def json(self):
                return {"ids": doc_ids, "request_body": {}}

        # Sanity-check the fixtures are reachable as this test's acting user, so a failure
        # below is the dispatch and not an invisible-records setup problem.
        FinancialDocument = get_model("FinancialDocument")
        self.assertEqual(await FinancialDocument.filter(id__in=doc_ids).count(), 2)

        response = await execute_method("FinancialDocument", "action_batch_record_payment", request=_Req())

        result = response["result"]
        self.assertEqual(result["model"], "BatchPaymentWizard")
        self.assertEqual(result["ctx"]["active_ids"], doc_ids)
