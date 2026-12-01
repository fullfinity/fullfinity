# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError


class SaleOrderSalePurchase(Model):
    """Extension of SaleOrder for dropship/auto-purchase functionality."""

    __inherit__ = "SaleOrder"

    # === Related Purchases (Computed) ===
    purchase_count = Integer(
        description="Purchases Count",
        aggregate=Count("purchase_orders"),
        store=False,
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def action_confirm(self):
        """Override to create dropship POs after confirmation."""
        # Dropshipping spawns a PurchaseOrder per vendor — models the salesperson confirming
        # the order has no access to. Trusted cross-domain cascade of the confirm; elevate it.
        with elevate():
            result = await super().action_confirm()
            await self._create_dropship_purchases()

        return result

    async def _is_dropship_line(self, line):
        """Is this line dropshipped?

        Read from Procurement, which is the question dropship actually answers: how is this
        line sourced — off the shelf, bought for it, or shipped direct by the vendor. Those
        are mutually exclusive, so the contradiction the old model allowed (Procurement
        "To Stock" AND a Dropship route, where the route silently won) cannot be expressed.

        The line's own choice wins; a blank one falls back to the product's setting. There
        is no third source. Dropship used to ALSO be selectable as a route, and this read
        the route as a fallback — a database is carried off that shape by
        `retire_the_dropship_route`, and the route no longer exists to consult.
        """
        if line.display_type != "Product" or not line.product_variant:
            return False

        if line.procurement:
            return line.procurement == "Dropship"

        await line.fetch_related("product_variant")
        await line.product_variant.fetch_related("product")
        product = line.product_variant.product
        return bool(product and product.procurement_trigger == "Dropship")

    async def _delivery_excluded_line_ids(self):
        """Exclude dropshipped lines from warehouse deliveries — the vendor ships them
        directly. The base delivery logic (sale_inventory) handles everything else
        (warehouse, routes, kits, auto-reservation), so we only declare which lines to
        skip rather than reimplementing delivery creation."""
        await self.fetch_related("lines")
        excluded = set()
        for line in self.lines or []:
            if await self._is_dropship_line(line):
                excluded.add(line.id)
        return excluded

    # =========================================================================
    # DROPSHIP PURCHASE CREATION
    # =========================================================================

    async def _create_dropship_purchases(self):
        """Create purchase orders for dropship lines grouped by vendor."""
        env = env_ctx.get()
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVendor = get_model("ProductVendor")
        TransferType = get_model("TransferType")

        # Find the Dropship operation type
        dropship_op_type = await TransferType.filter(move_type="Dropship").first()
        if not dropship_op_type:
            raise UserError(
                t(
                    "There is no Dropship operation type, so a dropshipped line cannot be "
                    "ordered from the vendor. Recreate one under Inventory > Operation "
                    "Types with its type set to Dropship."
                )
            )

        await self.fetch_related("lines", "contact", "company", "currency", "delivery_address")

        # Group dropship lines by vendor. A dropship line with no vendor is fatal, not
        # skippable: it has already been excluded from the warehouse delivery, so skipping
        # it silently leaves a confirmed customer line with no delivery AND no purchase
        # order — the goods are simply never ordered and nothing says so.
        unfulfillable = []
        vendor_lines = {}  # vendor_id -> [(so_line, product)]
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue

            if not await self._is_dropship_line(line):
                continue

            await line.fetch_related("product_variant", "uom")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            if not product:
                continue

            # The qualifying price tier, or the vendor's cheapest entry point when the line
            # is under every tier. Asking for less than the minimum is a fair question to put
            # to a vendor; committing to it is gated at PurchaseOrder.action_confirm, in
            # front of the buyer who can actually resolve it.
            vendor_entry = await ProductVendor.get_best_vendor(
                product=product,
                quantity=line.quantity or 1.0,
                product_variant=line.product_variant,
            ) or await ProductVendor.get_supply_floor(
                product=product, product_variant=line.product_variant
            )
            vendor = None
            if vendor_entry:
                await vendor_entry.fetch_related("vendor")
                vendor = vendor_entry.vendor
            if not vendor:
                unfulfillable.append(product.name)
                continue

            vendor_id = vendor.id
            if vendor_id not in vendor_lines:
                vendor_lines[vendor_id] = []
            vendor_lines[vendor_id].append((line, product))

        if unfulfillable:
            raise UserError(
                t(
                    "{products} would be dropshipped, but no vendor is set up to supply "
                    "them — so there is nobody to order from. Add a vendor on the "
                    "product's Purchase tab, or take the Dropship route off the line.",
                    products=summarize_list(sorted(set(unfulfillable))),
                )
            )

        if not vendor_lines:
            return

        # Create a PO per vendor
        for vendor_id, lines_products in vendor_lines.items():
            po = await PurchaseOrder.create(
                vendor=vendor_id,
                company=self.company.id,
                origin=self.name,
                expected_date=self.commitment_date or await company_today(self.company_id),
                sale_order=self.id,
                operation_type=dropship_op_type.id,
                # Deliver To follows from the sale order on the PO itself
                # (PurchaseOrder.compute_deliver_to), so the PO says where the goods go.
            )

            for so_line, product in lines_products:
                await self._add_dropship_po_line(po, so_line, so_line.quantity, product=product)

            # Confirming is what raises the dropship shipment (_create_receipts), and it
            # is also a commitment to the vendor — so it follows the company's own
            # Auto-Confirm Dropship Orders setting instead of being decided here. With it
            # off the buyer gets an RFQ to review, and the shipment appears when they
            # confirm it.
            await self._confirm_dropship_po(po)

    async def _add_dropship_po_line(self, po, so_line, quantity, product=None):
        """Put `quantity` of a dropshipped sale line onto `po` as a purchase line.

        One place builds a dropship PO line, so the confirm-time procurement and any
        later amendment price and describe it identically.
        """
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        SaleOrderLine = get_model("SaleOrderLine")

        await so_line.fetch_related("product_variant", "uom")
        if product is None:
            await so_line.product_variant.fetch_related("product")
            product = so_line.product_variant.product

        # get_cost_price resolves the variant's own cost, else the product's (the variant
        # field is `cost`, not `cost_price`), honouring the costing method.
        price = await so_line.product_variant.get_cost_price() or 0.0
        if not price and product:
            price = product.cost_price

        # The vendor's blanket agreement, when it has one for this product, is the price —
        # and the dropship draws it down like any other order to that vendor.
        terms = await PurchaseOrderLine.agreement_terms(po, so_line.product_variant, uom=so_line.uom)
        po_line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            product_variant=so_line.product_variant.id,
            description=so_line.description,
            quantity=quantity,
            uom=so_line.uom.id if so_line.uom else None,
            unit_price=terms["unit_price"] if terms else price,
            sale_line=so_line.id,
            agreement_line=terms["agreement_line"] if terms else None,
        )

        # The convenience pointer names the FIRST purchase raised for this line; a line
        # procured more than once is read from `purchase_lines` (the PO-line back-link),
        # which is the side that can hold them all.
        if not so_line.purchase_line_id:
            await SaleOrderLine.update([so_line], purchase_line=po_line[0].id)
        return po_line[0]

    async def _dropship_vendor_for(self, so_line):
        """The vendor that supplies a dropshipped line, or None when none is set up."""
        ProductVendor = get_model("ProductVendor")
        await so_line.fetch_related("product_variant", "product_variant__product")
        product = so_line.product_variant.product if so_line.product_variant else None
        if not product:
            return None
        vendor_entry = await ProductVendor.get_best_vendor(
            product=product, quantity=so_line.quantity or 1.0, product_variant=so_line.product_variant,
        ) or await ProductVendor.get_supply_floor(
            product=product, product_variant=so_line.product_variant
        )
        if not vendor_entry:
            return None
        await vendor_entry.fetch_related("vendor")
        return vendor_entry.vendor

    async def _amendable_dropship_po(self, vendor_id):
        """This order's dropship PO for `vendor_id` that may still be changed.

        Only a PRE-CONFIRMED purchase order (RFQ/Sent) qualifies. Once confirmed it is a
        commitment the vendor holds — quite possibly already being picked — so extra
        demand goes onto a new order rather than silently rewriting that one.
        """
        PurchaseOrder = get_model("PurchaseOrder")
        return await (
            PurchaseOrder.filter(
                sale_order=self.id, vendor=vendor_id, state__in=["RFQ", "Sent"],
            )
            .order_by("id ASC")
            .first()
        )

    async def _procure_dropship_delta(self, so_line, quantity):
        """Order `quantity` more of a dropshipped line from its vendor.

        Grows this order's still-open RFQ where there is one — nothing is committed yet,
        so the buyer sees one order for the true total. Otherwise the extra units get
        their own purchase order, which is also what happens the first time a line is
        procured after the order was confirmed.
        """
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        TransferType = get_model("TransferType")

        if (quantity or 0.0) <= 1e-9:
            return None

        vendor = await self._dropship_vendor_for(so_line)
        if not vendor:
            # Same failure the confirm-time procurement refuses on: a dropship line with
            # no vendor has no delivery AND no purchase order, so the goods are simply
            # never ordered. Say so rather than let it pass silently.
            await so_line.fetch_related("product_variant", "product_variant__product")
            product = so_line.product_variant.product if so_line.product_variant else None
            raise UserError(
                t(
                    "{product} would be dropshipped, but no vendor is set up to supply it "
                    "— so there is nobody to order from. Add a vendor on the product's "
                    "Purchase tab, or take the Dropship route off the line.",
                    product=(product.name if product else so_line.description or ""),
                )
            )

        po = await self._amendable_dropship_po(vendor.id)
        if po:
            existing = await PurchaseOrderLine.filter(order=po.id, sale_line=so_line.id).first()
            if existing:
                await existing.update(quantity=existing.quantity + quantity)
            else:
                await self._add_dropship_po_line(po, so_line, quantity)
            return po

        dropship_op_type = await TransferType.filter(move_type="Dropship").first()
        if not dropship_op_type:
            raise UserError(
                t(
                    "There is no Dropship operation type, so a dropshipped line cannot be "
                    "ordered from the vendor. Recreate one under Inventory > Operation "
                    "Types with its type set to Dropship."
                )
            )

        await self.fetch_related("company", "contact", "delivery_address")
        po = await PurchaseOrder.create(
            vendor=vendor.id,
            company=self.company.id if self.company else None,
            origin=self.name,
            expected_date=self.commitment_date or await company_today(self.company_id),
            sale_order=self.id,
            operation_type=dropship_op_type.id,
        )
        await self._add_dropship_po_line(po, so_line, quantity)
        await self._confirm_dropship_po(po)
        return po

    async def _reduce_dropship_demand(self, so_line, reduction):
        """Trim `reduction` units of a dropshipped line from the vendor orders.

        Only a pre-confirmed order can be trimmed, newest first — the same
        strip-the-newest rule a reduced delivery follows, so the oldest commitment is the
        last thing disturbed. Whatever a confirmed order still holds is left exactly as
        it is and reported on it: the vendor may already be shipping, and quietly
        shrinking a live commitment is how you end up receiving goods you cancelled while
        the paperwork claims otherwise.
        """
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        remaining = reduction or 0.0
        if remaining <= 1e-9:
            return

        po_lines = await (
            PurchaseOrderLine.filter(sale_line=so_line.id)
            .prefetch_related("order")
            .order_by("id DESC")
            .all()
        )
        for po_line in po_lines:
            if remaining <= 1e-9:
                break
            if not po_line.order or po_line.order.state not in ("RFQ", "Sent"):
                continue
            take = min(po_line.quantity, remaining)
            if take <= 1e-9:
                continue
            new_qty = po_line.quantity - take
            if new_qty <= 1e-9:
                await PurchaseOrderLine.delete([po_line])
            else:
                await po_line.update(quantity=new_qty)
            remaining -= take

        if remaining > 1e-9:
            for po_line in po_lines:
                if po_line.order and po_line.order.state == "Purchase Order":
                    await self._notify_dropship_locked(po_line.order, so_line, remaining)
                    break

    async def _notify_dropship_locked(self, po, so_line, unabsorbed):
        """Tell the buyer their confirmed dropship order now exceeds what the customer wants."""
        Message = get_model("Message")

        user = await get_current_user(self)
        if not user:
            return  # a note needs an author; a job/system context leaves the record alone
        await user.fetch_related("contact")
        if not user.contact:
            return

        await so_line.fetch_related("product_variant")
        product = so_line.product_variant.name if so_line.product_variant else t("this line")
        body = t(
            "{order} was reduced by {quantity} of {product}, but this purchase order is "
            "already confirmed with the vendor. Amend or cancel it with them if the goods "
            "have not shipped.",
            order=self.name or "",
            quantity=unabsorbed,
            product=product,
        )
        await Message.create_message(
            body=body,
            subject=t("Dropship quantity reduced on the sales order"),
            author=user.contact,
            message_type="Note",
            model="PurchaseOrder",
            document=po.id,
            contacts=[],
            attachments=[],
        )

    async def _confirm_dropship_po(self, po):
        """Confirm a dropship PO when the company's settings say to.

        Left unconfirmed, the PO is an RFQ the buyer actions — and the dropship shipment
        is raised by that confirmation, whenever it comes.

        Resolved against the ORDER's company, not the reader's: a dropship raised for
        another company answers to that company's policy, and this runs elevated inside
        the confirm cascade where the reader may be neither.

        The buy-to-stock path gates the same commitment on its route step's Auto-Confirm
        flag, and this deliberately no longer mirrors it. That flag belongs to a step the
        route machinery executes, one a business can vary per route; the dropship step was
        never executed at all and existed only to hold this boolean.
        """
        Configuration = get_model("Configuration")
        await self.fetch_related("company")
        if await Configuration.get_config(
            "purchase_dropship_auto_confirm", self.company.id if self.company else None
        ):
            # Leaves the RFQ standing rather than raising when the vendor's terms outrun the
            # line: a purchasing term must not refuse the customer's order.
            await po.auto_confirm_from_procurement()

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_view_purchases(self):
        """View related purchase orders."""
        env = env_ctx.get()
        PurchaseOrder = get_model("PurchaseOrder")

        purchases = await PurchaseOrder.filter(sale_order=self.id).all()
        purchase_ids = [p.id for p in purchases]

        if not purchase_ids:
            return

        # One purchase opens as that purchase. A list of one is a screen whose only content
        # is a row you have to click to reach the thing you asked for — the Deliveries button
        # beside this one has always known that (SaleOrder.action_view_deliveries).
        if len(purchase_ids) == 1:
            return await get_action(
                model="PurchaseOrder",
                record_id=purchase_ids[0],
            )

        return await get_action(
            model="PurchaseOrder",
            global_filter=f"Q(id__in={purchase_ids})",
        )


class SaleOrderLineSalePurchase(Model):
    """Extension of SaleOrderLine for dropship linking."""

    __inherit__ = "SaleOrderLine"

    # Every way a purchase can source a sale line, offered by the module that fulfils it.
    #
    # "On Demand"/"To Order" mean "buy this line's shortfall when the order is confirmed",
    # which the Buy route does — so they arrive with purchasing, not before it. Base
    # sale_inventory can only serve from stock and declares only "To Stock" (see
    # SaleOrderLineInventory.procurement for what offering them unconditionally cost).
    # This bridge is implicit, so it is present whenever Sales and Purchase both are.
    #
    # "Dropship" is a way of SOURCING a line too — the vendor ships it straight to the
    # customer — so it belongs beside the others rather than on `route`.
    _selection_add = {"procurement": ["On Demand", "To Order", "Dropship"]}
    # Blank on a line is not "no answer" — it means "use the product's own Procurement", which
    # is the honest state once this bridge is gone and none of these modes can be fulfilled.
    # So these clear rather than falling back to "To Stock", which would stamp a per-line
    # instruction nobody wrote onto every line that had merely been left to the product.
    _selection_ondelete = {
        "procurement": {"On Demand": "clear", "To Order": "clear", "Dropship": "clear"}
    }

    # Link to auto-created PO line (for dropship)
    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="sale_lines",
        description="Purchase Line",
        on_delete="SET NULL",
        hint="Auto-created purchase order line (dropship)",
    )

    async def create(cls, records):
        """A dropship line added to a CONFIRMED order is ordered from its vendor.

        `_create_dropship_purchases` runs inside `action_confirm`, so a line arriving
        afterwards had neither a delivery (it is excluded from the warehouse on purpose)
        nor a purchase order — the goods were never ordered and nothing said so. The
        warehouse-side counterpart lives in the inventory bridge; this is the same fix on
        the procurement side.
        """
        lines = await super().create(records)

        with elevate():
            for line in lines:
                await line.fetch_related("order")
                order = line.order
                if not order or order.state != "Confirmed" or line.display_type != "Product":
                    continue
                if not await order._is_dropship_line(line):
                    continue
                await order._procure_dropship_delta(line, line.quantity)

        return lines

    async def update(cls, records, **vals):
        """Follow a dropship line's quantity change through to the vendor's order."""
        moves = []
        if "quantity" in vals:
            for record in records:
                await record.fetch_related("order")
                order = record.order
                if not order or order.state != "Confirmed":
                    continue
                if not await order._is_dropship_line(record):
                    continue
                delta = (vals["quantity"] or 0.0) - record.quantity
                if abs(delta) > 1e-9:
                    moves.append((record, order, delta))

        result = await super().update(records, **vals)

        # Reading and writing purchase documents is beyond a salesperson's rights; the
        # authorization is the order edit itself, the same trusted boundary the delivery
        # cascade uses.
        with elevate():
            for record, order, delta in moves:
                if delta > 0:
                    await order._procure_dropship_delta(record, delta)
                else:
                    await order._reduce_dropship_demand(record, -delta)

        return result

    async def _create_additive_delivery(self, delta):
        """A dropshipped line never gets a warehouse delivery — not at confirm, and not
        when its quantity grows afterwards.

        `SaleOrder._delivery_excluded_line_ids` only guards delivery creation at confirm
        time. This is the OTHER delivery path: raising the quantity on an already-confirmed
        order ships the increment from the warehouse, and it checked only warehouse /
        product / transfer type — so a dropshipped line quietly grew a delivery for goods
        the vendor is shipping direct.
        """
        await self.fetch_related("order")
        if self.order and await self.order._is_dropship_line(self):
            return
        return await super()._create_additive_delivery(delta)


class ProductSalePurchase(Model):
    """Lets a product default to being dropshipped.

    Mirrors how purchase_inventory/mrp contribute "On Demand": the module that can fulfil
    the mode is the module that offers it, so the choice never appears without a handler.
    """

    __inherit__ = "Product"

    _selection_add = {"procurement_trigger": ["Dropship"]}


class ProductVariantSalePurchase(Model):
    """Mirror the "Dropship" procurement mode onto the variant's related field.

    The variant's Procurement picker writes through to the template, so a mode offered on
    one form has to be offered on the other — otherwise dropship is unreachable from the
    variant. Same mirror purchase_inventory/mrp do for "On Demand".
    """

    __inherit__ = "ProductVariant"

    _selection_add = {"procurement_trigger": ["Dropship"]}
