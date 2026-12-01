# SPDX-License-Identifier: Apache-2.0
"""
Tests for customer returns / RMA (SaleReturn).

Covers:
- SaleOrder._create_return_draft pre-fills a draft return from the order's
  product lines (shared by the Return Items wizard and the delivery-return door).
- SaleReturnWizard.action_create_confirm creates and confirms a return in one step.
- SaleReturn.action_confirm issues a Credit Note for the returned lines and
  marks the return Done.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module sales -k test_sale_return
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.utils import serialize


class SaleReturnTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        cls.currency = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.contact = await Contact.create(name="Return Test Customer")
        cls.pricelist = await Pricelist.filter(active=True).first()
        if not cls.pricelist:
            cls.pricelist = await Pricelist.create(name="Default", currency=cls.currency)

        cls.product = await Product.create(name="Return Test Product", track_inventory=False)
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    async def _confirmed_order(self, qty=5, price=100.0):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy="Ordered Quantities",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Returnable widget",
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=price,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def _order_line(self, order):
        return await get_model("SaleOrderLine").filter(order=order.id, display_type="Product").first()

    async def _mark_delivered(self, order, qty):
        """Set delivered qty manually (Service line = Manual source, base allows
        it) so the line becomes returnable without an inventory module."""
        line = await self._order_line(order)
        await line.update(qty_delivered=qty)
        return await self._order_line(order)

    async def _invoice_and_post(self, order):
        """Invoice the confirmed order and post it, so its lines carry a
        positive qty_invoiced (the basis for a credit on return)."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        await order.fetch_related("lines")
        for line in order.lines:
            if line.display_type == "Product":
                await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
                for il in line.invoice_lines or []:
                    doc = il.financial_document
                    if doc and doc.state == "Draft":
                        await doc.post()


class TestSaleReturn(SaleReturnTestBase):
    async def test_create_return_prefills_from_delivered(self):
        """Pre-filled return quantity defaults to what's returnable (delivered),
        not the ordered amount."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._mark_delivered(order, 5)

        await order._create_return_draft()

        SaleReturn = get_model("SaleReturn")
        returns = await SaleReturn.filter(sale_order=order).prefetch_related("lines").all()
        self.assertEqual(len(returns), 1)
        ret = returns[0]
        self.assertEqual(ret.state, "Draft")
        self.assertTrue(ret.name.startswith("RMA-"))

        product_lines = [l for l in ret.lines if l.quantity]
        self.assertEqual(len(product_lines), 1)
        self.assertEqual(product_lines[0].quantity, 5)
        self.assertEqual(product_lines[0].unit_price, 100.0)

    async def test_cannot_return_when_nothing_delivered_or_invoiced(self):
        """A confirmed order with no delivered/invoiced qty has nothing to return."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        with self.assertRaises(UserError):
            await order._create_return_draft()

    async def test_return_items_action_errors_instead_of_opening_empty_wizard(self):
        """Return Items on an order with nothing returnable raises (toast), rather
        than opening an empty grid; once something is delivered it opens the wizard."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)

        with self.assertRaises(UserError):
            await order.action_return_items()

        await self._mark_delivered(order, 5)
        result = await order.action_return_items()
        self.assertEqual(result["type"], "wizard")
        self.assertEqual(result["model"], "SaleReturnWizard")

    async def test_confirm_issues_credit_note_for_invoiced_qty(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        Journal = get_model("Journal")
        if not await Journal.filter(type="Sale").first():
            self.skipTest("no sales journal seeded")

        order = await self._confirmed_order(qty=5, price=100.0)
        await self._invoice_and_post(order)

        await order._create_return_draft()

        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()

        # Partial return: only 2 of the 5 units.
        line = [l for l in ret.lines if l.quantity][0]
        await line.update(quantity=2)

        await ret.action_confirm()

        ret = await SaleReturn.filter(id=ret.id).first()
        self.assertEqual(ret.state, "Done")
        self.assertIsNotNone(ret.credit_note_id)

        FinancialDocument = get_model("FinancialDocument")
        credit_note = await FinancialDocument.filter(id=ret.credit_note_id).prefetch_related("lines").first()
        self.assertEqual(credit_note.type, "Credit Note")
        # The credit note is posted on confirm, not left as a stranded draft.
        self.assertEqual(credit_note.state, "Posted")
        cn_product_lines = [l for l in credit_note.lines if l.display_type == "Product"]
        self.assertEqual(len(cn_product_lines), 1)
        self.assertEqual(cn_product_lines[0].quantity, 2)
        self.assertEqual(cn_product_lines[0].unit_price, 100.0)

    async def test_credit_note_carries_line_discount(self):
        """A discounted line must credit the discounted amount: the discount flows
        onto the return line and the credit-note line, so the refund matches what
        was invoiced (not the pre-discount price)."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        Journal = get_model("Journal")
        if not await Journal.filter(type="Sale").first():
            self.skipTest("no sales journal seeded")

        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            invoice_policy="Ordered Quantities",
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="Discounted widget",
            product_variant=self.variant.id, quantity=5, unit_price=100.0, discount=10.0,
        )
        order = await SaleOrder.filter(id=order.id).first()
        await order.action_confirm()
        await self._invoice_and_post(order)

        await order._create_return_draft()
        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        rline = [l for l in ret.lines if l.quantity][0]
        # Discount carried onto the return line by the prefill.
        self.assertEqual(rline.discount, 10.0)

        await ret.action_confirm()
        ret = await SaleReturn.filter(id=ret.id).first()

        FinancialDocument = get_model("FinancialDocument")
        credit_note = await FinancialDocument.filter(id=ret.credit_note_id).prefetch_related("lines").first()
        cn_line = [l for l in credit_note.lines if l.display_type == "Product"][0]
        self.assertEqual(cn_line.unit_price, 100.0)
        self.assertEqual(cn_line.discount, 10.0)
        # Subtotal reflects the discount: 5 × 100 × (1 − 0.10) = 450, not 500.
        self.assertAlmostEqual(float(cn_line.subtotal or 0), 450.0, places=2)

    async def test_return_blocked_by_unapplied_down_payment(self):
        """A posted, unapplied down payment isn't netted by any final invoice, so a
        line credit can't refund it — confirming a return must fail loudly rather
        than strand the advance."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        Journal = get_model("Journal")
        if not await Journal.filter(type="Sale").first():
            self.skipTest("no sales journal seeded")

        order = await self._confirmed_order(qty=5, price=100.0)
        await self._invoice_and_post(order)

        # Register that posted invoice as an unapplied advance against the order.
        line = await self._order_line(order)
        await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
        inv = line.invoice_lines[0].financial_document
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")
        await SaleOrderDownPayment.create(order=order.id, invoice=inv.id, applied=False)

        await order._create_return_draft()
        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        with self.assertRaises(UserError):
            await ret.action_confirm()

    async def test_no_credit_note_when_delivered_but_uninvoiced(self):
        """A return of delivered-but-uninvoiced goods nets delivered down and
        marks the return Done, but issues NO credit note — there's nothing
        billed to refund."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._mark_delivered(order, 3)

        await order._create_return_draft()
        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        await ret.action_confirm()

        ret = await SaleReturn.filter(id=ret.id).first()
        self.assertEqual(ret.state, "Done")
        self.assertIsNone(ret.credit_note_id)

    async def test_cannot_return_more_than_returnable(self):
        """Confirming a return for more than the returnable quantity is rejected."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._mark_delivered(order, 3)

        await order._create_return_draft()
        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        line = [l for l in ret.lines if l.quantity][0]
        # Pre-fill capped the line at 3 (delivered); pushing it to 5 must be refused.
        await line.update(quantity=5)
        with self.assertRaises(UserError):
            await ret.action_confirm()

    async def test_cancel_resets_manual_delivered_qty(self):
        """Cancelling an order clears manually-tracked delivered quantities."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        order = await self._confirmed_order(qty=5, price=100.0)
        line = await self._mark_delivered(order, 4)
        self.assertAlmostEqual(float(line.qty_delivered or 0), 4.0, places=2)

        await order.action_cancel()

        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.state, "Cancelled")
        line = await self._order_line(order)
        self.assertAlmostEqual(float(line.qty_delivered or 0), 0.0, places=2)

    async def test_cannot_return_unconfirmed_order(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=self.contact.id, pricelist=self.pricelist.id)
        with self.assertRaises(UserError):
            await order._create_return_draft()


class TestSaleReturnWizard(SaleReturnTestBase):
    """The Return Items wizard is a transient model with an in-memory OneToMany line
    grid. These tests exercise that path end-to-end: build the wizard from posted
    inputs (Model.new), read self.lines in the action, and materialize a real return."""

    async def _wizard_line_inputs(self, order, qty_by_index):
        """Simulate the frontend submit: the wizard's default rows with a return
        quantity typed into the ones the user wants to send back."""
        SaleReturnWizard = get_model("SaleReturnWizard")
        defaults = await SaleReturnWizard._default_get({"active_id": order.id})
        inputs = []
        for i, wl in enumerate(defaults.get("lines") or []):
            inputs.append(
                {
                    "sale_order_line": wl.sale_order_line.id if wl.sale_order_line else None,
                    "product_variant": wl.product_variant.id if wl.product_variant else None,
                    "quantity": qty_by_index.get(i, 0.0),
                }
            )
        return inputs

    async def test_wizard_round_trips_the_payload_the_browser_posts(self):
        """Drive the wizard the way the client does: serialize the wizard instance (what
        `/api/action-meta` hands the browser), type a quantity into the returned rows, and
        post them straight back into `Model.new` (what `/api/execute` does).

        The hand-built inputs the other tests use can't see this: the grid's rows are
        in-memory records whose relations exist ONLY in that payload, and when the
        serializer dropped a nested row's relations every row came back with no order line
        — so the wizard reported "Enter a return quantity on at least one line" over a grid
        the user had just filled in."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=3, price=10.0)
        await self._mark_delivered(order, 3)

        SaleReturnWizard = get_model("SaleReturnWizard")
        payload = await serialize(await SaleReturnWizard.new({}, True, ctx={"active_id": order.id}))
        rows = payload.get("lines") or []
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].get("sale_order_line"), f"row lost its order line: {rows[0]}")

        rows = [{**rows[0], "quantity": 3, "command": "E"}]
        wizard = await SaleReturnWizard.new({**payload, "lines": rows}, ctx={"active_id": order.id})
        sale_return = await wizard._create_return()

        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(id=sale_return.id).prefetch_related("lines").first()
        product_lines = [l for l in ret.lines if (l.quantity or 0) > 0]
        self.assertEqual(len(product_lines), 1)
        self.assertEqual(product_lines[0].quantity, 3)

    async def test_wizard_default_lines_prefill_returnable_at_zero_qty(self):
        """Opening the wizard lists the returnable lines, each with a returnable cap
        and a return quantity defaulted to 0 (so a subset return needs no pruning)."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._mark_delivered(order, 5)

        SaleReturnWizard = get_model("SaleReturnWizard")
        defaults = await SaleReturnWizard._default_get({"active_id": order.id})
        lines = defaults.get("lines") or []
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].returnable, 5)
        self.assertEqual(lines[0].quantity, 0.0)
        self.assertIsNotNone(lines[0].product_variant)

    async def test_wizard_create_and_confirm(self):
        """Create & Confirm builds the return from the lines with a positive quantity,
        confirms it, and the created return line carries its product (transient-O2M
        round-trip + the LazyRelation FK fix)."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        Journal = get_model("Journal")
        if not await Journal.filter(type="Sale").first():
            self.skipTest("no sales journal seeded")

        order = await self._confirmed_order(qty=5, price=100.0)
        await self._invoice_and_post(order)  # qty_invoiced=5 → returnable=5, creditable

        SaleReturnWizard = get_model("SaleReturnWizard")
        inputs = await self._wizard_line_inputs(order, {0: 2.0})
        wizard = await SaleReturnWizard.new({"order": order.id, "reason": "Damaged", "lines": inputs})
        result = await wizard.action_create_confirm()
        self.assertEqual(result.get("type"), "close")

        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        self.assertIsNotNone(ret)
        self.assertEqual(ret.state, "Done")
        self.assertEqual(ret.reason, "Damaged")
        product_lines = [l for l in ret.lines if (l.quantity or 0) > 0]
        self.assertEqual(len(product_lines), 1)
        self.assertEqual(product_lines[0].quantity, 2)
        # The empty-product regression: the return line must carry its variant.
        self.assertIsNotNone(product_lines[0].product_variant_id)

    async def test_wizard_requires_a_positive_line(self):
        """Confirming with every line left at 0 is rejected — nothing to return."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._mark_delivered(order, 5)

        SaleReturnWizard = get_model("SaleReturnWizard")
        inputs = await self._wizard_line_inputs(order, {})  # all zero
        wizard = await SaleReturnWizard.new({"order": order.id, "lines": inputs})
        with self.assertRaises(UserError):
            await wizard.action_create_confirm()

    async def test_wizard_caps_at_returnable(self):
        """Entering more than the returnable quantity is capped, never exceeded."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._mark_delivered(order, 3)  # returnable = 3

        SaleReturnWizard = get_model("SaleReturnWizard")
        inputs = await self._wizard_line_inputs(order, {0: 10.0})  # over-enter
        wizard = await SaleReturnWizard.new({"order": order.id, "lines": inputs})
        await wizard.action_create_draft()

        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        line = [l for l in ret.lines if (l.quantity or 0) > 0][0]
        self.assertEqual(line.quantity, 3)


class TestConfirmedOrderQuantityEdits(SaleReturnTestBase):
    """Owner-per-concept quantity rules on a confirmed order. The ordered qty is the
    agreement and moves freely — up (new demand) or down — until it would cross the
    shipped/invoiced floor (max(qty_delivered, qty_invoiced)); below that a reduction
    is a Return, not an edit. A settled Done/Cancelled order is frozen. These assert
    the *inventory-agnostic* rule (Service line, manual delivered/invoiced) — the
    open-delivery resize itself is covered in the sale_inventory suite."""

    async def test_can_increase_quantity_on_confirmed_order(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        line = await self._order_line(order)
        await line.update(quantity=8)
        line = await self._order_line(order)
        self.assertAlmostEqual(float(line.quantity), 8.0, places=2)

    async def test_can_reduce_above_shipped_floor(self):
        """Nothing delivered/invoiced → floor is 0 → reduce freely (the common
        pre-shipment case)."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        line = await self._order_line(order)
        await line.update(quantity=3)
        line = await self._order_line(order)
        self.assertAlmostEqual(float(line.quantity), 3.0, places=2)

    async def test_can_reduce_down_to_shipped_floor(self):
        """Reducing to exactly what's been delivered is allowed (open portion → 0)."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._mark_delivered(order, 3)
        line = await self._order_line(order)
        await line.update(quantity=3)
        line = await self._order_line(order)
        self.assertAlmostEqual(float(line.quantity), 3.0, places=2)

    async def test_cannot_reduce_below_delivered_floor(self):
        """Below what's shipped is a Return, not an edit — blocked."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._mark_delivered(order, 3)
        line = await self._order_line(order)
        with self.assertRaises(UserError):
            await line.update(quantity=2)

    async def test_cannot_reduce_below_invoiced_floor(self):
        """The floor also protects billed units — can't un-bill by editing down."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await self._invoice_and_post(order)  # qty_invoiced = 5
        line = await self._order_line(order)
        with self.assertRaises(UserError):
            await line.update(quantity=3)

    async def test_cannot_change_quantity_on_cancelled_order(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)
        await order.action_cancel()
        line = await self._order_line(order)
        with self.assertRaises(UserError):
            await line.update(quantity=8)


class TestReturnCreditNoteUnderACitingRegime(SaleReturnTestBase):
    """Where the law requires a credit note to cite its invoice and say why, the credit note a
    return raises by itself still posts: it names the invoice the goods were billed on and the
    return."""

    async def test_the_return_credit_note_cites_its_invoice_and_says_why(self):
        from fullfinity.modules.invoicing.tests._citing_regime import require_credit_notes_to_cite_and_explain

        order = await self._confirmed_order(qty=5, price=100.0)
        await self._invoice_and_post(order)
        await require_credit_notes_to_cite_and_explain(order.company_id)
        await order._create_return_draft()
        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        await [l for l in ret.lines if l.quantity][0].update(quantity=2)
        await ret.action_confirm()

        ret = await SaleReturn.filter(id=ret.id).first()
        FinancialDocument = get_model("FinancialDocument")
        credit_note = await FinancialDocument.filter(id=ret.credit_note_id).first()
        line = await self._order_line(order)
        await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
        invoice = next(
            il.financial_document for il in line.invoice_lines
            if il.financial_document.type == "Customer Invoice"
        )
        self.assertEqual(credit_note.state, "Posted")
        self.assertEqual(credit_note.source_document, invoice.number)
        self.assertIn(ret.name, credit_note.credit_reason)
