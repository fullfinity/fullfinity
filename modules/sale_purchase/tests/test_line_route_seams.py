# SPDX-License-Identifier: Apache-2.0
"""What a per-line Route Override actually DOES, per route type.

The override is the highest-priority input to route resolution — it beats the product's
routes and the warehouse's — and until now it had no test of any kind. That is why a
Dropship override silently produced deliveries as usual and no purchase order: nothing
ever confirmed an order with a route set on a line.

These assert the OUTCOME of confirming such an order (a PO exists / an MO exists / the
line leaves the delivery / it is refused with a reason), not that a particular function
was reached. Each route type reaches the override through a different mechanism, so
tracing the code proves less than running it:

  Buy / Manufacture  -> ride TransferPlan.route into Transfer._procure_shortfall
  Dropship           -> decided earlier, at sale-order confirm in sale_purchase
  Wrong type         -> discarded by resolve_route, which is why it must not be offerable

Run with:
    ./fullfinity-server -c config.yaml test --module sale_purchase -k "seam"
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class LineRouteSeamBase(TestCase):
    async def setUp(self):
        await super().setUp()
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Seam Default", currency=currency.id)
        self.pricelist = pricelist

    async def _stocked_product(self, name, *, with_vendor=False, vendor_price=42.0):
        """A plain storable product — no supply route of its own, so anything that happens
        is attributable to the line override rather than the product's configuration."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductVendor = get_model("ProductVendor")
        Contact = get_model("Contact")

        product = await Product.create(name=name, track_inventory=True)
        if with_vendor:
            vendor = await Contact.create(name=f"{name} Vendor", is_vendor=True)
            await ProductVendor.create(
                product=product.id, vendor=vendor.id, price=vendor_price, min_qty=0.0
            )
        variant = await ProductVariant.filter(product=product.id).first()
        return product, variant

    async def _confirm_order_with_route(self, variant, route, *, quantity=2):
        """Confirm a one-line order carrying `route` as the line's override."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")

        customer = await Contact.create(name="Seam Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Seam line",
            quantity=quantity,
            unit_price=100.0,
            route=route.id if route else None,
        )
        await order.action_confirm()
        return order, (line[0] if hasattr(line, "__getitem__") else line)

    async def _confirm_order_with_procurement(self, variant, procurement, *, quantity=2):
        """Confirm a one-line order carrying `procurement` as the line's choice.

        The sibling of `_confirm_order_with_route`, and deliberately separate: Route says
        HOW a line is supplied, Procurement says WHEN — and dropship is the second, never
        the first. It used to be selectable as a route too, which is exactly how a line
        could read "To Stock" and be dropshipped anyway.
        """
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")

        customer = await Contact.create(name="Seam Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Seam line",
            quantity=quantity,
            unit_price=100.0,
            procurement=procurement,
        )
        await order.action_confirm()
        return order, (line[0] if hasattr(line, "__getitem__") else line)


class TestBuyOverrideSeam(LineRouteSeamBase):
    """Route says HOW to supply; Procurement says WHEN. They are separate axes.

    A Buy override on a To-Stock product used to do nothing at all and say nothing — the
    line waited on stock nobody had been told to buy. The fix is not to make the route
    imply on-demand (that conflates the axes); it is to give the line its own Procurement,
    so the salesperson can state both.
    """

    async def test_route_alone_does_not_procure_a_stocked_product(self):
        """Route is HOW, not WHEN — on its own it must not change what gets ordered."""
        Route = get_model("Route")
        PurchaseOrder = get_model("PurchaseOrder")

        buy = await Route.filter(code="BUY", active=True).first()
        if not buy:
            self.skipTest("BUY route not seeded")

        _product, variant = await self._stocked_product("Seam Buy Route Only", with_vendor=True)
        order, _line = await self._confirm_order_with_route(variant, buy)

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(
            len(pos), 0,
            "a route override alone must not turn a stocked product into a procured one",
        )

    async def test_line_procurement_on_order_procures_via_the_line_route(self):
        """Both axes stated: procure this line on demand (WHEN), by buying it (HOW)."""
        Route = get_model("Route")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        Contact = get_model("Contact")

        buy = await Route.filter(code="BUY", active=True).first()
        if not buy:
            self.skipTest("BUY route not seeded")

        _product, variant = await self._stocked_product("Seam Buy On Demand", with_vendor=True)
        customer = await Contact.create(name="Seam Buy Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Special order line",
            quantity=5,
            unit_price=100.0,
            route=buy.id,
            procurement="On Demand",
        )
        await order.action_confirm()

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertGreaterEqual(
            len(pos), 1,
            "a line marked On Demand must be procured, using the line's own route",
        )

    async def test_procured_po_line_names_our_product_to_the_vendor(self):
        """The PO the SO raises must describe the goods the way a buyer's own line does.

        Procurement used to write a bare `product.name`, and then — once the demand started
        carrying the sale line's text — the SALE description, which is written for the
        customer and drops the purchase one. The vendor gets our identity + purchase-side
        wording, exactly what `on_product_change` would have produced.
        """
        Route = get_model("Route")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVendor = get_model("ProductVendor")

        buy = await Route.filter(code="BUY", active=True).first()
        if not buy:
            self.skipTest("BUY route not seeded")

        product, variant = await self._stocked_product("Seam Buy Wording", with_vendor=True)
        await product.update(purchase_description="Grade A blanks, unfinished")
        order = await self._confirm_on_demand(variant, buy, description=None)

        po = (await get_model("PurchaseOrder").filter(sale_order=order.id).all())[0]
        await po.fetch_related("lines")
        vendor_entry = await ProductVendor.filter(product=product.id).first()
        expected = await PurchaseOrderLine.compose_description(variant, vendor_entry)
        self.assertEqual(po.lines[0].description, expected)
        self.assertIn("Grade A blanks, unfinished", po.lines[0].description)

    async def test_procured_po_line_appends_the_customers_instruction(self):
        """A spec the salesperson wrote has to reach the vendor building the goods — but
        APPENDED, so the line still says which of our products it is."""
        Route = get_model("Route")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVendor = get_model("ProductVendor")

        buy = await Route.filter(code="BUY", active=True).first()
        if not buy:
            self.skipTest("BUY route not seeded")

        product, variant = await self._stocked_product("Seam Buy Instruction", with_vendor=True)
        await product.update(purchase_description="Grade A blanks, unfinished")
        await variant.get_display_name()
        order = await self._confirm_on_demand(
            variant, buy, description=f"{variant.display_name}\nENGRAVED: Happy Birthday Bob"
        )

        po = (await get_model("PurchaseOrder").filter(sale_order=order.id).all())[0]
        await po.fetch_related("lines")
        vendor_entry = await ProductVendor.filter(product=product.id).first()
        base = await PurchaseOrderLine.compose_description(variant, vendor_entry)
        self.assertEqual(po.lines[0].description, f"{base}\nENGRAVED: Happy Birthday Bob")

    async def _confirm_on_demand(self, variant, route, *, description=None, quantity=5):
        """One On-Demand line on its own order, confirmed — the SO -> Buy -> PO path."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")

        await variant.get_display_name()
        customer = await Contact.create(name="Seam Buy Wording Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            # Left as what on_product_change writes unless the test says otherwise: the
            # identity alone, which must contribute nothing downstream.
            description=description or variant.display_name,
            quantity=quantity,
            unit_price=100.0,
            route=route.id,
            procurement="On Demand",
        )
        await order.action_confirm()
        return order

    async def test_blank_line_procurement_leaves_the_product_in_charge(self):
        """Blank means "use the product's setting" — the default changes nothing."""
        _product, variant = await self._stocked_product("Seam Buy Blank", with_vendor=True)
        order, line = await self._confirm_order_with_route(variant, None)
        self.assertIsNone(line.procurement)


class TestPurchasesStatButton(LineRouteSeamBase):
    """One purchase opens as that purchase, not as a list containing it."""

    async def test_a_single_purchase_opens_the_record(self):
        Route = get_model("Route")
        PurchaseOrder = get_model("PurchaseOrder")

        buy = await Route.filter(code="BUY", active=True).first()
        if not buy:
            self.skipTest("BUY route not seeded")

        _product, variant = await self._stocked_product("Seam Stat Button", with_vendor=True)
        order, _line = await self._confirm_order_with_procurement(variant, "To Order")
        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(len(pos), 1, "fixture should raise exactly one purchase")

        action = await order.action_view_purchases()

        self.assertEqual(
            action.get("record_id"), pos[0].id,
            "a list whose only content is one row is a click in the way of the answer",
        )


class TestDropshipOverrideSeam(LineRouteSeamBase):
    async def test_dropship_override_raises_a_po_and_skips_the_delivery(self):
        """The case that was broken: both halves have to happen, not one."""
        PurchaseOrder = get_model("PurchaseOrder")

        _product, variant = await self._stocked_product("Seam Dropship", with_vendor=True)
        order, line = await self._confirm_order_with_procurement(variant, "Dropship")

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertGreaterEqual(
            len(pos), 1, "a Dropship override must raise a purchase order to the vendor"
        )
        excluded = await order._delivery_excluded_line_ids()
        self.assertIn(line.id, excluded, "a dropshipped line must not also be delivered")

    async def test_dropship_override_without_a_vendor_is_refused(self):
        """Excluded from the delivery AND unable to raise a PO = the line would never ship.
        It has to refuse rather than confirm into nothing."""
        _product, variant = await self._stocked_product("Seam Dropship No Vendor")
        with self.assertRaises(UserError) as caught:
            await self._confirm_order_with_procurement(variant, "Dropship")
        self.assertIn("vendor", str(caught.exception).lower())


class TestWrongTypeOverrideSeam(LineRouteSeamBase):
    async def test_generated_warehouse_routes_are_not_offerable(self):
        """resolve_route discards a line route whose type does not match the chain being
        built, so an offerable Reception/Internal route would be a silent no-op. The picker
        filters on applies_to_sale_order precisely so that cannot be chosen."""
        Route = get_model("Route")
        wrong_type = await Route.filter(
            route_type__in=["Reception", "Internal", "Manufacturing"]
        ).all()
        offerable = [r.name for r in wrong_type if r.applies_to_sale_order]
        self.assertEqual(
            offerable, [], "a route type a sale line cannot drive must not be offerable"
        )

    async def test_no_override_still_uses_the_product_configuration(self):
        """The override is an override: absent, nothing about the normal path changes."""
        PurchaseOrder = get_model("PurchaseOrder")
        _product, variant = await self._stocked_product("Seam No Override")
        order, _line = await self._confirm_order_with_route(variant, None)

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(
            len(pos), 0, "a stocked product with no override must not procure anything"
        )


class TestDropshipTransferIsNotChained(LineRouteSeamBase):
    """A dropship ships Suppliers -> Customers and never touches our warehouse.

    Its operation type is `direction: Outbound`, so base chaining mapped it to the
    warehouse Delivery route: the transfer was rewritten to start at Output and two
    internal legs (Stock -> Packing Zone -> Output) were raised to feed it. One dropship
    then looked like three deliveries, and our own stock was being picked to supply goods
    the vendor ships direct.
    """

    async def test_dropship_transfer_keeps_supplier_to_customer_and_stands_alone(self):
        Location = get_model("Location")
        PurchaseOrder = get_model("PurchaseOrder")
        Transfer = get_model("Transfer")

        _product, variant = await self._stocked_product("Seam Chain Dropship", with_vendor=True)
        order, _line = await self._confirm_order_with_procurement(variant, "Dropship")

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertGreaterEqual(len(pos), 1)
        # The dropship PO arrives as an RFQ — committing to the vendor is the buyer's act
        # (the route step's Auto-Confirm flag, off by default). Confirming it is what
        # raises the shipment, which is what this test is actually about.
        self.assertEqual(pos[0].state, "RFQ")
        await pos[0].action_confirm()

        transfers = await Transfer.filter(origin=pos[0].name).prefetch_related(
            "transfer_type", "source_location", "dest_location"
        ).all()
        self.assertEqual(
            len(transfers), 1,
            "a dropship raises exactly one transfer — chaining it through the warehouse "
            "produced internal legs that picked our own stock",
        )
        only = transfers[0]
        self.assertEqual(only.transfer_type.move_type, "Dropship")
        self.assertEqual(only.source_location.location_type, "Supplier")
        self.assertEqual(only.dest_location.location_type, "Customer")


class TestDropshipDestination(LineRouteSeamBase):
    """A dropship has to say where the goods go, on both paths that create one.

    Nothing else on a purchase order implies it — the goods never reach our warehouse —
    and a PO raised by hand has no sale order to infer it from. Before this the transfer
    fell back to the VENDOR, addressing the shipment to the supplier it came from.
    """

    async def _dropship_type(self):
        ds = await get_model("TransferType").filter(move_type="Dropship").first()
        if not ds:
            self.skipTest("no Dropship operation type")
        return ds

    async def _manual_dropship_po(self, *, deliver_to=None):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Contact = get_model("Contact")

        ds_type = await self._dropship_type()
        vendor = await Contact.create(name="Manual DS Vendor", is_vendor=True)
        _product, variant = await self._stocked_product("Manual DS Product")
        po = await PurchaseOrder.create(
            vendor=vendor.id,
            operation_type=ds_type.id,
            deliver_to=deliver_to.id if deliver_to else None,
        )
        await PurchaseOrderLine.create(
            order=po.id, product_variant=variant.id, description="Dropship line",
            quantity=1, unit_price=5.0,
        )
        return po

    async def test_sale_order_stamps_the_customer_on_the_po(self):
        PurchaseOrder = get_model("PurchaseOrder")

        _product, variant = await self._stocked_product("Seam Deliver To", with_vendor=True)
        order, _line = await self._confirm_order_with_procurement(variant, "Dropship")

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertGreaterEqual(len(pos), 1)
        po = await PurchaseOrder.filter(id=pos[0].id).prefetch_related("deliver_to").first()
        await order.fetch_related("contact")
        self.assertIsNotNone(po.deliver_to)
        self.assertEqual(po.deliver_to.id, order.contact.id)

    async def test_linking_a_sale_order_fills_deliver_to_on_every_path(self):
        """Linking a sale order names its destination — through the API as on the form —
        and a destination set by hand on an order with no sale stands."""
        PurchaseOrder = get_model("PurchaseOrder")
        Contact = get_model("Contact")

        customer = await Contact.create(name="Linked DS Customer", is_customer=True)
        address = await Contact.create(
            name="Linked DS Dock", parent=customer.id, entity_type="Address",
        )
        sale = (await get_model("SaleOrder").create(
            contact=customer.id, delivery_address=address.id,
        ))[0]
        vendor = await Contact.create(name="Linked DS Vendor", is_vendor=True)

        po = (await PurchaseOrder.create(vendor=vendor.id, sale_order=sale.id))[0]
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.deliver_to_id, address.id)

        other = await Contact.create(name="Typed DS Customer", is_customer=True)
        typed = (await PurchaseOrder.create(vendor=vendor.id, deliver_to=other.id))[0]
        typed = await PurchaseOrder.filter(id=typed.id).first()
        self.assertEqual(typed.deliver_to_id, other.id)

        await typed.update(sale_order=sale.id)
        typed = await PurchaseOrder.filter(id=typed.id).first()
        self.assertEqual(typed.deliver_to_id, address.id)

        on_form = await PurchaseOrder.new(
            {"vendor": vendor.id, "sale_order": sale.id}, False
        )
        on_form, changed = await on_form.trigger_ui_effects("sale_order")
        self.assertEqual(on_form.deliver_to.id, address.id)
        self.assertIn("deliver_to", changed)

    async def test_manual_dropship_ships_to_the_customer_you_set(self):
        Transfer = get_model("Transfer")
        Contact = get_model("Contact")

        customer = await Contact.create(name="Manual DS Customer", is_customer=True)
        po = await self._manual_dropship_po(deliver_to=customer)
        await po.action_confirm()

        transfers = await Transfer.filter(origin=po.name).prefetch_related("contact").all()
        self.assertEqual(len(transfers), 1)
        self.assertEqual(
            transfers[0].contact.id, customer.id,
            "the shipment must be addressed to the customer, not the vendor it came from",
        )

    async def test_manual_dropship_without_a_destination_is_refused(self):
        po = await self._manual_dropship_po()
        with self.assertRaises(UserError) as caught:
            await po.action_confirm()
        self.assertIn("deliver to", str(caught.exception).lower())

    async def test_dropship_transfer_can_actually_be_validated(self):
        """The whole point of the transfer is to be marked done. `TransferMove.move_type`
        did not accept "Dropship" — the value its own TransferType has always allowed — so
        validating one failed at the moment it recorded the move, and no dropship could
        ever complete."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        Contact = get_model("Contact")

        customer = await Contact.create(name="Validated DS Customer", is_customer=True)
        po = await self._manual_dropship_po(deliver_to=customer)
        await po.action_confirm()

        transfer = await Transfer.filter(origin=po.name).first()
        self.assertIsNotNone(transfer)
        for line in await TransferLine.filter(transfer=transfer.id).all():
            await line.update(done_qty=line.planned_qty or 1)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        done = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(done.state, "Done")

    async def test_validating_a_dropship_moves_no_stock(self):
        """The goods never enter our warehouse, so no stock level may change — at either
        end. The move and its ledger row are still written: the transaction happened and
        has to be traceable; it just is not OUR stock."""
        StockLevel = get_model("StockLevel")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        TransferMove = get_model("TransferMove")
        Contact = get_model("Contact")

        customer = await Contact.create(name="No-Stock DS Customer", is_customer=True)
        po = await self._manual_dropship_po(deliver_to=customer)
        await po.action_confirm()

        before = {
            (l.product_variant_id, l.location_id): l.quantity
            for l in await StockLevel.filter().all()
        }

        transfer = await Transfer.filter(origin=po.name).first()
        for line in await TransferLine.filter(transfer=transfer.id).all():
            await line.update(done_qty=line.planned_qty or 1)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        after = {
            (l.product_variant_id, l.location_id): l.quantity
            for l in await StockLevel.filter().all()
        }
        self.assertEqual(
            before, after,
            "a dropship must leave every stock level untouched — it moves goods we never held",
        )

        # ...but it IS recorded, so the movement remains traceable.
        moves = await TransferMove.filter(transfer=transfer.id).all()
        self.assertGreaterEqual(len(moves), 1)
        self.assertTrue(all(m.move_type == "Dropship" for m in moves))


class TestDropshipIsAProcurementMode(LineRouteSeamBase):
    """Dropship answers "how is this line sourced", alongside To Stock and On Demand.

    As a route it could coexist with Procurement "To Stock" — a combination the model
    allowed, nothing honoured, and the route silently won. As a procurement value that
    state cannot be expressed at all.
    """

    async def test_procurement_dropship_dropships_the_line(self):
        PurchaseOrder = get_model("PurchaseOrder")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")

        _product, variant = await self._stocked_product("Proc Dropship", with_vendor=True)
        customer = await Contact.create(name="Proc DS Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Dropshipped by procurement",
            quantity=2,
            unit_price=50.0,
            procurement="Dropship",
        )
        await order.action_confirm()

        excluded = await order._delivery_excluded_line_ids()
        line_id = line[0].id if hasattr(line, "__getitem__") else line.id
        self.assertIn(line_id, excluded, "a Dropship line must leave the warehouse delivery")
        self.assertGreaterEqual(
            len(await PurchaseOrder.filter(sale_order=order.id).all()), 1,
            "a Dropship line must raise a purchase order to the vendor",
        )

    async def test_to_stock_line_is_never_dropshipped(self):
        """The contradiction that started this: the answer is now unrepresentable."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")

        _product, variant = await self._stocked_product("Proc To Stock", with_vendor=True)
        customer = await Contact.create(name="Proc TS Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="From stock",
            quantity=2,
            unit_price=50.0,
            procurement="To Stock",
        )

        excluded = await order._delivery_excluded_line_ids()
        line_id = line[0].id if hasattr(line, "__getitem__") else line.id
        self.assertNotIn(line_id, excluded)

    async def test_product_can_default_to_dropship(self):
        """Set once on the product rather than on every line."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")

        product, variant = await self._stocked_product("Always Dropshipped", with_vendor=True)
        await product.update(procurement_trigger="Dropship")

        customer = await Contact.create(name="Product DS Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id,
            description="Product-level dropship", quantity=1, unit_price=10.0,
        )

        excluded = await order._delivery_excluded_line_ids()
        line_id = line[0].id if hasattr(line, "__getitem__") else line.id
        self.assertIn(line_id, excluded)

    async def test_choosing_a_product_leaves_procurement_blank(self):
        """Blank is this field's normal state — it means "follow the product", resolved
        live. It used to be FILLED with the product's setting on selection, and a stored
        value wins forever: that snapshot froze whatever was read at the time, so changing
        a product's Procurement stopped reaching any existing line."""
        SaleOrderLine = get_model("SaleOrderLine")

        product, variant = await self._stocked_product("Fill Procurement", with_vendor=True)
        await product.update(procurement_trigger="Dropship")

        line = await SaleOrderLine.new({"product_variant": variant})
        await line.on_sale_product_clear_procurement()
        self.assertIsNone(line.procurement, "the cell stays blank — the placeholder says why")

    async def test_changing_the_product_clears_an_override(self):
        """An override chosen for one product must not survive onto another."""
        SaleOrderLine = get_model("SaleOrderLine")

        product, variant = await self._stocked_product("Keep My Choice", with_vendor=True)
        await product.update(procurement_trigger="Dropship")

        line = await SaleOrderLine.new({"product_variant": variant, "procurement": "To Stock"})
        await line.on_sale_product_clear_procurement()
        self.assertIsNone(line.procurement)


class TestChainedLegResolvesItsDemand(TestCase):
    """A chained leg has to answer for the sale line it serves, without claiming it.

    An internal leg deliberately carries NO sale_line — one that did would double-count
    delivered quantity. But the line's Procurement still has to reach it: a "To Stock" line
    was reported on its delivery as "on order, no action needed", because the leg could not
    see the override and fell back to the product's On Demand. So the demand is resolved by
    walking the origin chain: read-only, no attribution.
    """

    async def _chain(self, *, line_procurement, product_trigger):
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Pricelist = get_model("Pricelist")
        Contact = get_model("Contact")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        warehouse = await Warehouse.create(name="Chain WH", code=f"CHW{uuid.uuid4().hex[:4]}")
        tt = await TransferType.filter(warehouse=warehouse.id, direction="Internal").first()
        product = await Product.create(
            name=f"Chain Product {uuid.uuid4().hex[:6]}",
            track_inventory=True,
            procurement_trigger=product_trigger,
        )
        variant = await ProductVariant.filter(product=product.id).first()

        pricelist = await Pricelist.filter(active=True).first()
        customer = await Contact.create(name="Chain Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id,
            description="Chained", quantity=2, unit_price=10.0,
            procurement=line_procurement,
        )
        line_id = line[0].id if hasattr(line, "__getitem__") else line.id

        # The originating leg carries the demand link; the downstream leg does not.
        first = await Transfer.create(transfer_type=tt, warehouse=warehouse)
        await TransferPlan.create(
            transfer=first, product_variant=variant, quantity=2, sale_line=line_id
        )
        second = await Transfer.create(
            transfer_type=tt, warehouse=warehouse, origin_transfer=first
        )
        leg_plan = await TransferPlan.create(
            transfer=second, product_variant=variant, quantity=2
        )
        return second, (leg_plan[0] if hasattr(leg_plan, "__getitem__") else leg_plan), product

    async def test_leg_sees_the_line_override_not_the_product(self):
        second, leg_plan, product = await self._chain(
            line_procurement="To Stock", product_trigger="On Demand"
        )
        self.assertEqual(
            await second._plan_procurement_trigger(leg_plan, product), "To Stock",
            "the chained leg must answer with the line's Procurement, not the product's",
        )

    async def test_leg_falls_back_to_the_product_when_the_line_is_blank(self):
        second, leg_plan, product = await self._chain(
            line_procurement=None, product_trigger="On Demand"
        )
        self.assertEqual(
            await second._plan_procurement_trigger(leg_plan, product), "On Demand"
        )

    async def test_a_blank_line_follows_the_product_AFTER_it_changes(self):
        """The whole point of leaving the cell blank: the product's setting is read at
        consumption, not copied at selection. Three orders shipped from stock with no
        purchase raised because a copy taken earlier said "To Stock" while the product had
        already been set to "To Order"."""
        second, leg_plan, product = await self._chain(
            line_procurement=None, product_trigger="To Stock"
        )
        self.assertEqual(
            await second._plan_procurement_trigger(leg_plan, product), "To Stock"
        )

        await product.update(procurement_trigger="To Order")

        self.assertEqual(
            await second._plan_procurement_trigger(leg_plan, product), "To Order",
            "a blank line must follow the product's CURRENT setting, not one snapshotted earlier",
        )


class TestDropshipAmendmentAfterConfirmation(LineRouteSeamBase):
    """A confirmed order's dropship demand has to reach the vendor.

    The warehouse side grows its open picking; the purchase side grows the RFQ while it
    is still pre-confirmed, and raises a new order once the vendor holds a commitment.
    """

    async def test_increase_grows_the_open_rfq(self):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        SaleOrderLine = get_model("SaleOrderLine")

        _product, variant = await self._stocked_product("Amend Grow", with_vendor=True)
        order, line = await self._confirm_order_with_procurement(variant, "Dropship", quantity=2)

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0].state, "RFQ")

        await SaleOrderLine.update([line], quantity=5)

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(len(pos), 1, "an un-committed RFQ absorbs the increase")
        po_lines = await PurchaseOrderLine.filter(order=pos[0].id, sale_line=line.id).all()
        self.assertEqual(len(po_lines), 1)
        self.assertAlmostEqual(float(po_lines[0].quantity), 5.0, places=2)

    async def test_increase_after_the_vendor_is_committed_raises_a_new_po(self):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        SaleOrderLine = get_model("SaleOrderLine")

        _product, variant = await self._stocked_product("Amend Committed", with_vendor=True)
        order, line = await self._confirm_order_with_procurement(variant, "Dropship", quantity=2)

        original = (await PurchaseOrder.filter(sale_order=order.id).all())[0]
        await original.action_confirm()  # the buyer commits to the vendor

        await SaleOrderLine.update([line], quantity=5)

        pos = await PurchaseOrder.filter(sale_order=order.id).order_by("id ASC").all()
        self.assertEqual(len(pos), 2, "a committed order is never rewritten")
        original = await PurchaseOrder.filter(id=original.id).first()
        original_lines = await PurchaseOrderLine.filter(order=original.id, sale_line=line.id).all()
        self.assertAlmostEqual(float(original_lines[0].quantity), 2.0, places=2)
        new_lines = await PurchaseOrderLine.filter(order=pos[1].id, sale_line=line.id).all()
        self.assertAlmostEqual(float(new_lines[0].quantity), 3.0, places=2)

    async def test_new_dropship_line_on_a_confirmed_order_is_ordered(self):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        SaleOrderLine = get_model("SaleOrderLine")

        _product, variant = await self._stocked_product("Amend First", with_vendor=True)
        order, _line = await self._confirm_order_with_procurement(variant, "Dropship", quantity=2)

        _p2, variant2 = await self._stocked_product("Amend Added", with_vendor=True)
        added = await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant2.id,
            description="Added dropship line", quantity=4, unit_price=100.0,
            procurement="Dropship",
        )
        added_line = added[0]

        po_lines = await PurchaseOrderLine.filter(sale_line=added_line.id).all()
        self.assertTrue(po_lines, "a line added after confirmation still gets ordered")
        self.assertAlmostEqual(sum(float(p.quantity) for p in po_lines), 4.0, places=2)

    async def test_decrease_trims_the_open_rfq(self):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        SaleOrderLine = get_model("SaleOrderLine")

        _product, variant = await self._stocked_product("Amend Trim", with_vendor=True)
        order, line = await self._confirm_order_with_procurement(variant, "Dropship", quantity=6)

        await SaleOrderLine.update([line], quantity=2)

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        po_lines = await PurchaseOrderLine.filter(order=pos[0].id, sale_line=line.id).all()
        self.assertAlmostEqual(float(po_lines[0].quantity), 2.0, places=2)



class TestMadeToOrderIsCostedAtItsOwnPurchase(LineRouteSeamBase):
    """A "To Order" sale is costed at what ITS OWN goods cost.

    Untracked on purpose. With lots the fault also shows up as the wrong lot, which can at
    least be argued about on screen; without them there is nothing to see — the delivery
    consumes the location's oldest layer and the order reports another batch's cost as its
    margin, silently. That is the case this exists for.
    """

    async def _fifo_to_order_product(self, name):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        ProductVendor = get_model("ProductVendor")
        Contact = get_model("Contact")

        category = await ProductCategory.create(name=f"{name} Cat", costing_method="FIFO")
        # cost_price 0, so any value on a layer must have come from a purchase price.
        product = await Product.create(
            name=name,
            track_inventory=True,
            tracking="None",
            category=category.id,
            cost_price=0.0,
        )
        vendor = await Contact.create(name=f"{name} Vendor", is_vendor=True)
        await ProductVendor.create(
            product=product.id, vendor=vendor.id, price=10.0, min_qty=0.0
        )
        variant = await ProductVariant.filter(product=product.id).first()
        return product, variant

    async def test_the_delivery_consumes_its_own_purchase_not_the_cheaper_older_stock(self):
        CostLayer = get_model("CostLayer")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        product, variant = await self._fifo_to_order_product("MTO Costing")
        if not variant:
            self.skipTest("product variant fixture not found")

        order, _line = await self._confirm_order_with_procurement(variant, "To Order", quantity=5)

        delivery = await Transfer.filter(
            transfer_type__move_type="Delivery", origin=order.name
        ).first()
        if not delivery or not delivery.source_location_id:
            self.skipTest("delivery not raised for this fixture")
        await delivery.fetch_related("source_location")
        stock_location = delivery.source_location

        # Older, cheaper stock of the same product, in the bin the delivery draws from.
        # FIFO would reach for this first, which is exactly what must not happen.
        await get_model("StockLevel").update_quantity(
            product_variant=variant, location=stock_location, quantity_change=20
        )
        await product.fetch_related("uom")
        await CostLayer.create(
            product_variant=variant,
            location=stock_location,
            uom=product.uom,
            quantity=20,
            remaining_qty=20,
            unit_cost=6.0,
            total_cost=120.0,
            move_type="Receipt",
        )

        # Receive what the customer's order actually paid for.
        po = await PurchaseOrder.filter(sale_order=order.id).first()
        self.assertIsNotNone(po, "a To Order line must raise a purchase")
        for po_line in await PurchaseOrderLine.filter(order=po.id).all():
            await po_line.update(unit_price=10.0)
        await po.action_confirm()
        receipt = await Transfer.filter(purchase_order=po.id).first()
        self.assertIsNotNone(receipt, "confirming the purchase must raise a receipt")
        for line in await TransferLine.filter(transfer=receipt.id).all():
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

        # Ship it.
        delivery = await Transfer.filter(id=delivery.id).first()
        await delivery.reserve_available_stock()
        for line in await TransferLine.filter(transfer=delivery.id).all():
            await line.update(done_qty=line.planned_qty)
        await delivery.action_validate()

        issues = await CostLayer.filter(
            product_variant=variant.id, quantity__lt=0
        ).order_by("id ASC").all()
        self.assertTrue(issues, "shipping must record an issue layer")
        shipped_qty = sum(abs(l.quantity or 0) for l in issues)
        shipped_cost = sum(abs(l.quantity or 0) * float(l.unit_cost or 0) for l in issues)
        self.assertAlmostEqual(
            shipped_cost / shipped_qty, 10.0, places=2,
            msg="the order was costed at cheaper stock it did not buy",
        )


class TestMadeToOrderPicksItsOwnBatch(LineRouteSeamBase):
    """Reservation's half of the peg: a made-to-order pick takes the batch that order
    bought, not whatever the removal strategy reaches first.

    Lot-tracked here, because that is the only case where reservation has a choice to get
    wrong — untracked units are interchangeable and costing carries the whole answer.
    """

    async def _lot_tracked_to_order_product(self, name):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductVendor = get_model("ProductVendor")
        Contact = get_model("Contact")

        product = await Product.create(
            name=name, track_inventory=True, tracking="Lot", cost_price=0.0
        )
        vendor = await Contact.create(name=f"{name} Vendor", is_vendor=True)
        await ProductVendor.create(
            product=product.id, vendor=vendor.id, price=10.0, min_qty=0.0
        )
        variant = await ProductVariant.filter(product=product.id).first()
        return product, variant

    async def test_it_reserves_the_received_lot_not_the_oldest_one(self):
        Lot = get_model("Lot")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        product, variant = await self._lot_tracked_to_order_product("MTO Batch")
        if not variant:
            self.skipTest("product variant fixture not found")

        order, _line = await self._confirm_order_with_procurement(variant, "To Order", quantity=3)
        delivery = await Transfer.filter(
            transfer_type__move_type="Delivery", origin=order.name
        ).first()
        if not delivery or not delivery.source_location_id:
            self.skipTest("delivery not raised for this fixture")
        await delivery.fetch_related("source_location")
        stock_location = delivery.source_location

        # An older batch already on the shelf. FIFO reaches for this one first.
        old_lot = await Lot.create(name="MTO-OLD", product=product.id, lot_type="Lot")
        await get_model("StockLevel").update_quantity(
            product_variant=variant, location=stock_location, quantity_change=20, lot=old_lot
        )

        # Receive the order's own goods, under their own lot.
        po = await PurchaseOrder.filter(sale_order=order.id).first()
        self.assertIsNotNone(po, "a To Order line must raise a purchase")
        await po.action_confirm()
        receipt = await Transfer.filter(purchase_order=po.id).first()
        self.assertIsNotNone(receipt)
        own_lot = await Lot.create(name="MTO-OWN", product=product.id, lot_type="Lot")
        for line in await TransferLine.filter(transfer=receipt.id).all():
            await line.update(done_qty=line.planned_qty, lot=own_lot)
        await receipt.action_validate()

        delivery = await Transfer.filter(id=delivery.id).first()
        await delivery.reserve_available_stock()

        held = await TransferLine.filter(
            transfer=delivery.id, reservation__isnotnull=True
        ).prefetch_related("lot").all()
        self.assertTrue(held, "the delivery must hold stock once its supply has landed")
        self.assertEqual(
            {line.lot.name for line in held if line.lot}, {"MTO-OWN"},
            "the pick took the oldest batch instead of the one this order bought",
        )


class TestMadeToOrderReleasesAMultiStepFlow(LineRouteSeamBase):
    """A "To Order" sale through a two-step reception and a two-step delivery reserves its
    pick once the bought goods are put away in Stock.

    The release fired only on the dock Receipt (goods at Input, nothing to reserve) and
    looked only at Delivery-type legs (the ship leg, sourcing from Output) — so the pick, the
    one leg that draws on Stock, stayed Waiting forever and no button could recover it.
    """

    async def test_the_pick_reserves_when_the_putaway_lands_in_stock(self):
        Warehouse = get_model("Warehouse")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        Contact = get_model("Contact")

        company = await get_model("Company").filter().order_by("id ASC").first()
        warehouse = await Warehouse.create(name="MTO Two Step", code="MTO2", company=company.id)
        warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()
        await warehouse.update(reception_steps="Two-Step", delivery_steps="Two-Step")
        warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()

        _product, variant = await self._stocked_product("MTO Two Step Item", with_vendor=True)
        customer = await Contact.create(name="MTO Two Step Customer", is_customer=True)
        order = await SaleOrder.create(
            contact=customer.id, pricelist=self.pricelist.id, warehouse=warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id,
            description="MTO line", quantity=3, unit_price=100.0, procurement="To Order",
        )
        await order.action_confirm()

        po = await PurchaseOrder.filter(sale_order=order.id).first()
        self.assertIsNotNone(po, "a To Order line must raise a purchase")
        await po.action_confirm()

        async def validate(transfer):
            transfer = await Transfer.filter(id=transfer.id).first()
            for line in await TransferLine.filter(transfer=transfer.id).all():
                await line.update(done_qty=line.planned_qty)
            await transfer.action_validate()

        receipt = await Transfer.filter(
            purchase_order=po.id, transfer_type__move_type="Receipt"
        ).first()
        self.assertIsNotNone(receipt)
        await validate(receipt)
        putaway = await Transfer.filter(
            purchase_order=po.id, transfer_type__move_type="Internal"
        ).first()
        self.assertIsNotNone(putaway, "a two-step reception must raise its put-away leg")
        await validate(putaway)

        pick = await Transfer.filter(
            sale_order=order.id, transfer_type__move_type="Internal"
        ).first()
        self.assertIsNotNone(pick, "a two-step delivery must raise its pick leg")
        lines = await TransferLine.filter(transfer=pick.id).all()
        reserved = sum(line.reserved_qty for line in lines)
        self.assertAlmostEqual(reserved, 3.0, places=3, msg="the pick never reserved the goods bought for it")
