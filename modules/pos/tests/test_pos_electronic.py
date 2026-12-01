# SPDX-License-Identifier: Apache-2.0
"""POS electronic-payment plumbing that is provider-agnostic: the QR / account-to-
account path where a provider webhook (not the cashier) confirms the payment. We
drive `PaymentTransaction.process_gateway_response` directly — exactly what
`online_payment/routes/webhook.py` calls — and assert the POS hook turns the
captured transaction into a `PosTender`, idempotently, without booking a
per-transaction `Payment` (POS reconciles at session close).

Self-contained (the test runner imports each test file standalone, so no relative
imports across test modules).

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module pos
"""

import uuid
from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, as_company


class PosElectronicBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        cls.Company = get_model("Company")
        cls.Currency = get_model("Currency")
        cls.Account = get_model("Account")
        cls.Journal = get_model("Journal")
        cls.Sequence = get_model("Sequence")
        cls.Integration = get_model("Integration")
        cls.Warehouse = get_model("Warehouse")
        cls.Location = get_model("Location")
        cls.Product = get_model("Product")
        cls.ProductVariant = get_model("ProductVariant")
        cls.TransferMove = get_model("TransferMove")
        cls.PosRegister = get_model("PosRegister")
        cls.PosTenderType = get_model("PosTenderType")
        cls.RegisterSession = get_model("RegisterSession")
        cls.PosSale = get_model("PosSale")
        cls.PaymentTransaction = get_model("PaymentTransaction")

        u = uuid.uuid4().hex[:8]
        cls.company = await cls.Company.filter().first()
        await cls.company.fetch_related("currency")
        cls.currency = cls.company.currency or await cls.Currency.filter().first()
        if not cls.company.currency:
            await cls.company.update(currency=cls.currency.id)

        cls.warehouse = await cls.Warehouse.filter().first()
        await cls.warehouse.fetch_related("location_stock", "company")
        cls.stock_loc = cls.warehouse.location_stock
        cls.company = cls.warehouse.company or cls.company
        cls.customer_loc = await cls.Location.filter(location_type="Customer").first() or await cls.Location.create(
            name=f"Customers {u}", location_type="Customer"
        )

        cls.sales_account = await cls.Account.create(name=f"Sales {u}", code=f"4000-{u}", type="Income")
        cls.cash_account = await cls.Account.create(name=f"Cash {u}", code=f"1000-{u}", type="Bank and Cash")
        cls.diff_account = await cls.Account.create(name=f"Diff {u}", code=f"6900-{u}", type="Expense")
        sseq = await cls.Sequence.create(identifier=f"sj_{u}", prefix=f"SJ{u}-", size=5, next_number=1)
        cseq = await cls.Sequence.create(identifier=f"cj_{u}", prefix=f"CJ{u}-", size=5, next_number=1)
        cls.sale_journal = await cls.Journal.create(
            name=f"SJ {u}", type="Sale", default_account=cls.sales_account.id,
            company=cls.company.id, currency=cls.currency.id, numbering_sequence=sseq.id,
        )
        cls.cash_journal = await cls.Journal.create(
            name=f"CJ {u}", type="Cash", default_account=cls.cash_account.id,
            company=cls.company.id, currency=cls.currency.id, numbering_sequence=cseq.id,
        )
        cls.cash_tender = await cls.PosTenderType.create(
            name=f"Cash {u}", kind="Cash", journal=cls.cash_journal.id, is_cash=True, company=cls.company.id
        )

    async def _qr_tender(self):
        u = uuid.uuid4().hex[:6]
        qr_account = await self.Account.create(name=f"QR Clearing {u}", code=f"1020-{u}", type="Bank and Cash")
        qr_seq = await self.Sequence.create(identifier=f"pos_qr_{u}", prefix="POSQ-", size=5, next_number=1)
        qr_journal = await self.Journal.create(
            name=f"POS QR {u}", type="Bank", default_account=qr_account.id,
            company=self.company.id, currency=self.currency.id, numbering_sequence=qr_seq.id,
        )
        integ = await self.Integration.create(
            name=f"UPI {u}", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"),  enabled=True,
        )
        tender = await self.PosTenderType.create(
            name=f"UPI {u}", kind="QR", journal=qr_journal.id, integration=integ.id, company=self.company.id
        )
        return integ, tender

    async def _card_tender(self):
        u = uuid.uuid4().hex[:6]
        card_account = await self.Account.create(name=f"Card {u}", code=f"1030-{u}", type="Bank and Cash")
        card_seq = await self.Sequence.create(identifier=f"pos_card_{u}", prefix="POSK-", size=5, next_number=1)
        card_journal = await self.Journal.create(
            name=f"POS Card {u}", type="Bank", default_account=card_account.id,
            company=self.company.id, currency=self.currency.id, numbering_sequence=card_seq.id,
        )
        integ = await self.Integration.create(
            name=f"Card Provider {u}", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"),  enabled=True,
        )
        tender = await self.PosTenderType.create(
            name=f"Card {u}", kind="Card", journal=card_journal.id, integration=integ.id, company=self.company.id
        )
        return integ, tender

    async def _card_register(self, card_tender, reader="tmr_test"):
        """A register accepting cash + the card tender, with the reader set on the
        register↔tender link (where the per-till reader now lives)."""
        u = uuid.uuid4().hex[:6]
        reg = await self.PosRegister.create(
            name=f"Reg {u}", code=f"R{u[:3]}", company=self.company.id,
            warehouse=self.warehouse.id, stock_location=self.stock_loc.id,
            customer_location=self.customer_loc.id, sale_journal=self.sale_journal.id,
            sales_account=self.sales_account.id, cash_difference_account=self.diff_account.id,
            tender_types=[["link", self.cash_tender.id], ["link", card_tender.id]],
        )
        if reader is not None:
            # One reader per TILL — it lives on the register beside the other hardware, not
            # on the register↔tender link (a till has a single card reader).
            await reg.update(terminal_reference=reader)
        return reg

    async def _register(self):
        u = uuid.uuid4().hex[:6]
        return await self.PosRegister.create(
            name=f"Reg {u}", code=f"R{u[:3]}", company=self.company.id,
            warehouse=self.warehouse.id, stock_location=self.stock_loc.id,
            customer_location=self.customer_loc.id, sale_journal=self.sale_journal.id,
            sales_account=self.sales_account.id, cash_difference_account=self.diff_account.id,
            tender_types=[["link", self.cash_tender.id]],
        )

    async def _product(self, price):
        u = uuid.uuid4().hex[:6]
        product = await self.Product.create(name=f"Item {u}", track_inventory=True, sale_price=price)
        variant = await self.ProductVariant.filter(product=product.id).first()
        await self.TransferMove.record(
            product_variant=variant, quantity=20, dest_location=self.stock_loc,
            move_type="Receipt", unit_cost=5.0, origin="seed",
        )
        return variant


class TestPosQrWebhook(PosElectronicBase):
    async def test_qr_webhook_capture_creates_tender_and_finalizes(self):
        integ, qr_tender = await self._qr_tender()
        variant = await self._product(60.0)
        register = await self._register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=60.0)

        # The transaction collect_qr would have opened, awaiting the bank webhook.
        txn = await self.PaymentTransaction.create(
            integration=integ.id, amount=60.0, currency=self.currency.id, company=self.company.id,
            document_model="PosSale", document_id=sale.id, state="Pending",
            pending_action_data={"pos_tender_type_id": qr_tender.id, "pos_amount": 60.0, "pos_tip": 0.0},
        )
        # The webhook route calls exactly this.
        await txn.process_gateway_response(status="captured", gateway_reference="upi_abc", payment_method_type="upi")

        await sale.fetch_related("tenders", "tenders__transaction")
        self.assertEqual(len(sale.tenders), 1)
        tender = sale.tenders[0]
        self.assertAlmostEqual(float(tender.amount), 60.0, places=2)
        self.assertEqual(tender.transaction.state, "Captured")
        self.assertIsNone(tender.transaction.payment_id)  # POS books at close, not here

        await sale.action_finalize()
        self.assertEqual(sale.state, "Done")

    async def test_duplicate_webhook_does_not_double_tender(self):
        integ, qr_tender = await self._qr_tender()
        variant = await self._product(20.0)
        register = await self._register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=20.0)

        txn = await self.PaymentTransaction.create(
            integration=integ.id, amount=20.0, currency=self.currency.id, company=self.company.id,
            document_model="PosSale", document_id=sale.id, state="Pending",
            pending_action_data={"pos_tender_type_id": qr_tender.id, "pos_amount": 20.0, "pos_tip": 0.0},
        )
        await txn.process_gateway_response(status="captured", gateway_reference="upi_dup")
        await txn.process_gateway_response(status="captured", gateway_reference="upi_dup")  # retry

        await sale.fetch_related("tenders")
        self.assertEqual(len(sale.tenders), 1)

    async def test_collect_qr_requires_integration(self):
        variant = await self._product(15.0)
        register = await self._register()
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        await self.PosSale.quote(
            register.id, sess["id"], lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 15.0}], sale_uuid="qr-noint"
        )
        # The cash tender has no payment integration bound.
        with self.assertRaises(UserError):
            await self.PosSale.collect_qr("qr-noint", self.cash_tender.id, amount=15.0)


async def _fake_collect_ok(self, transaction, reader_reference, amount, tip=0.0):
    """Stand-in for a provider's terminal_collect (e.g. payment_stripe) so the POS
    orchestration can be tested without depending on any specific provider module."""
    return {
        "status": "captured",
        "gateway_reference": "pi_fake",
        "payment_method_details": {"brand": "visa", "last4": "4242"},
        "error_message": None,
    }


class TestPosCardCollect(PosElectronicBase):
    """PosSale.collect_terminal orchestration, with the provider hook patched. Proves
    the POS layer (tender creation, tip, idempotency, no-Payment booking, reader guard)
    is correct independent of which provider supplies terminal_collect."""

    async def test_collect_terminal_creates_tender_with_tip(self):
        integ, card = await self._card_tender()
        variant = await self._product(40.0)
        register = await self._card_register(card)
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        await self.PosSale.quote(
            register.id, sess["id"], lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 40.0}], sale_uuid="card-x"
        )
        with patch.object(get_model("Integration"), "terminal_collect", _fake_collect_ok):
            res = await self.PosSale.collect_terminal("card-x", card.id, amount=40.0, tip=5.0)
        self.assertEqual(res["status"], "captured")
        self.assertEqual(res["last4"], "4242")

        sale = await self.PosSale.filter(uuid="card-x").first()
        await sale.fetch_related("tenders", "tenders__transaction")
        self.assertEqual(len(sale.tenders), 1)
        tender = sale.tenders[0]
        self.assertAlmostEqual(float(tender.amount), 40.0, places=2)
        self.assertAlmostEqual(float(tender.tip), 5.0, places=2)
        self.assertEqual(tender.transaction.state, "Captured")
        self.assertIsNone(tender.transaction.payment_id)  # POS books at close, not here

    async def test_collect_terminal_idempotent_on_collect_ref(self):
        integ, card = await self._card_tender()
        variant = await self._product(30.0)
        register = await self._card_register(card)
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        await self.PosSale.quote(
            register.id, sess["id"], lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 30.0}], sale_uuid="card-idem"
        )
        ref = uuid.uuid4().hex
        with patch.object(get_model("Integration"), "terminal_collect", _fake_collect_ok):
            r1 = await self.PosSale.collect_terminal("card-idem", card.id, amount=30.0, collect_ref=ref)
            r2 = await self.PosSale.collect_terminal("card-idem", card.id, amount=30.0, collect_ref=ref)
        self.assertEqual(r1["status"], "captured")
        self.assertEqual(r2["transaction_reference"], r1["transaction_reference"])
        sale = await self.PosSale.filter(uuid="card-idem").first()
        await sale.fetch_related("tenders")
        self.assertEqual(len(sale.tenders), 1)  # one charge, one tender

    async def test_collect_terminal_without_reader_rejected(self):
        integ, card = await self._card_tender()
        variant = await self._product(10.0)
        register = await self._card_register(card, reader=None)  # linked, but no reader set
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        await self.PosSale.quote(
            register.id, sess["id"], lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 10.0}], sale_uuid="card-nr"
        )
        with self.assertRaises(UserError):
            await self.PosSale.collect_terminal("card-nr", card.id, amount=10.0)


class TestPosAutoTender(PosElectronicBase):
    """Enabling a payment provider auto-provisions the matching POS tender.

    Every enable below runs inside `as_company(...)`, and that is not ceremony: `enabled` is
    company_scoped, so "enabled" is only meaningful for a company, and the provisioning reads
    `env.company_id` to decide which company's journal the tender posts to. With no company in
    force — which is where a bare test env starts, since its user has no default company —
    that resolves to None, the journal lookup returns nothing and provisioning bails silently.
    A settings save cannot reach that state; it always acts for a company.
    """

    async def test_terminal_provider_creates_card_tender(self):
        Integration = get_model("Integration")
        integ = await Integration.create(
            name=f"Stripey {uuid.uuid4().hex[:6]}", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), 
        )

        async def yes(self):
            return True

        with patch.object(Integration, "supports_terminal", yes), as_company(self.company.id):
            await integ.update(enabled=True)  # the enabled-watch fires provisioning
            await integ.update(enabled=True)  # idempotent

        cards = await self.PosTenderType.filter(integration=integ.id, kind="Card").all()
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].integration_id, integ.id)
        self.assertIsNotNone(cards[0].journal_id)

    async def test_non_enable_update_provisions_nothing(self):
        Integration = get_model("Integration")
        integ = await Integration.create(
            name=f"Stripey {uuid.uuid4().hex[:6]}", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), 
        )

        async def yes(self):
            return True

        with patch.object(Integration, "supports_terminal", yes), as_company(self.company.id):
            await integ.update(name="renamed")  # no `enabled` in vals -> no provisioning
        self.assertEqual(await self.PosTenderType.filter(integration=integ.id).count(), 0)

    async def test_qr_capable_provider_creates_qr_tender_only(self):
        Integration = get_model("Integration")
        integ = await Integration.create(
            name=f"UPIish {uuid.uuid4().hex[:6]}", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"),
        )

        async def yes(self):
            return True

        # QR is a provider CAPABILITY (supports_qr), independent of the web
        # payment_integration_type — so a Checkout-on-web provider still gets a POS QR
        # tender. supports_terminal defaults False → QR only, no Card.
        with patch.object(Integration, "supports_qr", yes), as_company(self.company.id):
            await integ.update(enabled=True)
        self.assertEqual(await self.PosTenderType.filter(integration=integ.id, kind="QR").count(), 1)
        self.assertEqual(await self.PosTenderType.filter(integration=integ.id, kind="Card").count(), 0)

    async def test_non_payment_integration_creates_nothing(self):
        Integration = get_model("Integration")
        integ = await Integration.create(
            name=f"Shipper {uuid.uuid4().hex[:6]}", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), 
        )
        await integ.pos_ensure_tenders()
        self.assertEqual(await self.PosTenderType.filter(integration=integ.id).count(), 0)


class TestPosRefundToCard(PosElectronicBase):
    """Refund a completed sale back to its original tenders, incl. provider card refund."""

    async def test_refund_card_sale_refunds_provider_and_restores_stock(self):
        StockLevel = get_model("StockLevel")
        integ, card = await self._card_tender()
        variant = await self._product(40.0)
        register = await self._card_register(card)
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        before = await StockLevel.get_quantity(variant, self.stock_loc)

        await self.PosSale.quote(
            register.id, sess["id"], lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 40.0}], sale_uuid="ref-1"
        )
        with patch.object(get_model("Integration"), "terminal_collect", _fake_collect_ok):
            await self.PosSale.collect_terminal("ref-1", card.id, amount=40.0)
        sale_receipt = await self.PosSale.pay("ref-1", tenders=[])
        self.assertEqual(sale_receipt["state"], "Done")
        sold = await StockLevel.get_quantity(variant, self.stock_loc)
        self.assertAlmostEqual(float(before) - float(sold), 1.0, places=2)

        refunds = []

        async def fake_refund(self, transaction, amount=None):
            refunds.append((transaction.id, amount))
            return {"success": True, "refund_reference": "re_1"}

        with patch.object(get_model("Integration"), "terminal_refund", fake_refund):
            r = await self.PosSale.refund_to_original("ref-1", sess["id"])
            r2 = await self.PosSale.refund_to_original("ref-1", sess["id"])  # idempotent

        self.assertEqual(r["state"], "Done")
        self.assertEqual(r["id"], r2["id"])  # same refund, not a second one
        self.assertEqual(len(refunds), 1)  # provider refunded exactly once
        self.assertAlmostEqual(refunds[0][1], 40.0, places=2)

        # Stock returned, original card transaction marked Refunded.
        after = await StockLevel.get_quantity(variant, self.stock_loc)
        self.assertAlmostEqual(float(after), float(before), places=2)
        orig = await self.PosSale.filter(uuid="ref-1").first()
        await orig.fetch_related("tenders", "tenders__transaction")
        self.assertEqual(orig.tenders[0].transaction.state, "Refunded")

    async def test_refund_failure_raises_and_no_double_refund(self):
        integ, card = await self._card_tender()
        variant = await self._product(25.0)
        register = await self._card_register(card)
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        await self.PosSale.quote(
            register.id, sess["id"], lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 25.0}], sale_uuid="ref-2"
        )
        with patch.object(get_model("Integration"), "terminal_collect", _fake_collect_ok):
            await self.PosSale.collect_terminal("ref-2", card.id, amount=25.0)
        await self.PosSale.pay("ref-2", tenders=[])

        async def fail_refund(self, transaction, amount=None):
            return {"success": False, "error_message": "Card refund declined"}

        with patch.object(get_model("Integration"), "terminal_refund", fail_refund):
            with self.assertRaises(UserError):
                await self.PosSale.refund_to_original("ref-2", sess["id"])
        # The transaction must NOT be marked refunded after a failed gateway refund.
        orig = await self.PosSale.filter(uuid="ref-2").first()
        await orig.fetch_related("tenders", "tenders__transaction")
        self.assertEqual(orig.tenders[0].transaction.state, "Captured")
