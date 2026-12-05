# SPDX-License-Identifier: Apache-2.0
import math
from datetime import date, datetime

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

# Availability status → indicator colour (Mantine palette). Lives beside the model
# so the computed summary payload and the status field stay in sync.
_STOCK_STATUS_COLORS = {"In Stock": "green", "Partial": "orange", "Out of Stock": "red"}


class SaleOrderLineInventory(Model):
    """Extension of SaleOrderLine to add inventory/delivery tracking."""

    __inherit__ = "SaleOrderLine"

    # === Quantity Tracking ===
    # Note: move_lines OneToMany is automatically created by TransferLineSales.sale_line ManyToOne
    delivery_auto_tracked = Boolean(
        description="Delivery Auto Tracked",
        calculate="compute_delivery_auto_tracked",
        store=False,
    )

    # === Per-line procurement override ===
    # Procurement answers WHEN to supply (on demand vs from stock); `route` below answers
    # HOW (buy / manufacture / dropship). They are separate axes, so the route override
    # deliberately does not imply on-demand — this does, on the axis it belongs to.
    #
    # Without it there was no per-line way to say "get this one specially": a stocked
    # product with no free stock and no reorder rule left the customer's line waiting on
    # stock nobody had been told to buy.
    procurement = Selection(
        # One question — how is this line sourced — with mutually exclusive answers, and
        # every answer is offered by the module that can actually fulfil it. Base
        # sale_inventory can only serve a line from stock, so "To Stock" is all it
        # declares; the demand-driven modes arrive with a supply bridge (sale_purchase →
        # Buy + Dropship, sale_mrp → Manufacture) via `_selection_add`, exactly as
        # Product.procurement_trigger and RouteStep.action are contributed.
        #
        # Declaring the demand-driven modes here regardless is what produced the dead end
        # this rule exists to prevent: on an inventory-only install the line offered "On
        # Demand" although no Supply route can exist, and confirm then failed with
        # "no supply method assigned" — pointing at a product setting that, for the same
        # reason, offered nothing to pick.
        choices=["To Stock"],
        # Stated explicitly rather than derived from `choices`, for the reason spelled out
        # on Product.procurement_trigger: the column width comes from what is declared
        # HERE, and every value a bridge contributes ("On Demand", "Dropship", …) has to
        # fit it. Derived, "To Stock" would cap the column at 8 and the failure would land
        # at INSERT, far from the `_selection_add` that caused it.
        max_length=20,
        description="Procurement",
        hint="Leave blank to use the product's own Procurement setting. On Demand procures "
        "this line when it is confirmed, using the line's Route if one is set, and serves "
        "it from stock already on hand where there is any. To Order procures the whole "
        "line specifically for this customer and never draws on that stock. Dropship has "
        "the vendor ship it straight to the customer, bypassing your warehouse. On a kit "
        "line the choice applies to the kit's components; left blank, each component "
        "follows its own Procurement setting.",
    )

    # Whether ANY route is offerable on a sale line. Without it the Route column showed
    # even when its picker was empty — decoration a user cannot act on. Mirrors
    # Product.has_supply_routes, which gates the product form's Supply Method picker the
    # same way.
    has_line_routes = Boolean(
        calculate="compute_has_line_routes",
        store=False,
        description="Has Selectable Routes",
    )

    @Model.calculate()
    async def compute_has_line_routes(self):
        Route = get_model("Route")
        count = await Route.filter(active=True, applies_to_sale_order=True).count()
        for record in self:
            record.has_line_routes = count > 0

    # === Per-line route override ===
    # When set, this route is used to fulfill this line specifically — useful
    # for drop-shipping a single product on an otherwise standard order, or
    # forcing a particular supply method.
    route = ManyToOne(
        "Route",
        related_name="sale_order_lines",
        description="Route",
        on_delete="SET NULL",
        hint="Override the default route for this line. Leave empty to use product/warehouse defaults.",
        filter="Q(active=True) & Q(applies_to_sale_order=True)",
    )

    # === Stock availability preview (quote-time) ===
    # While building a quote, salespeople need to see per line whether the chosen
    # product can be shipped now from the order's warehouse and, if not, when
    # incoming supply is expected. Both are non-stored: live stock moves
    # constantly, so they're recomputed on each read rather than persisted.
    stock_status = Selection(
        choices=["In Stock", "Partial", "Out of Stock"],
        calculate="compute_stock_status",
        store=False,
        description="Stock Status",
        hint="Availability at the order's warehouse. Blank for non-stocked lines (services, sections, notes).",
    )
    # The full breakdown behind the line's availability indicator, rendered in a
    # popover by the SummaryIndicator widget. Null for non-stocked lines (so the
    # indicator hides). Shape is the widget's generic payload:
    #   {status, color, uom, rows: [{label, value, type?}, …]}
    # Incoming/Expected/Warehouse rows appear only when they carry information.
    stock_summary = JSON(
        calculate="compute_stock_status",
        store=False,
        description="Stock Summary",
        hint="On-hand / reserved / incoming breakdown and expected date for this line's product at the order's warehouse.",
    )

    # === Packaging (ordering in packs) ===
    # Customers order in the unit the goods ship in — "4 cases", not "48 units".
    # The pack is an entry convenience over `quantity`, which stays the contract:
    # the pack count is DERIVED from the quantity on every path (`compute_packaging_qty`),
    # and typing a pack count on the form multiplies out to units
    # (`on_sale_packaging_change`). Fractional packs are allowed — a pack level is not an
    # order multiple. A caller outside the form states the quantity; one that states a
    # pack count the quantity contradicts is refused (`_refuse_packs_the_quantity_contradicts`).
    packaging = ManyToOne(
        "ProductPackaging",
        related_name="sale_order_lines",
        description="Packaging",
        on_delete="SET NULL",
        hint="Order in packs (e.g. Box of 12). The quantity follows the pack size.",
        filter="Q(product=product_variant__product) & (Q(product_variant__isnull=True) | Q(product_variant=product_variant))",
    )
    packaging_qty = Float(
        precision=3,
        description="Packs",
        hint="Number of packs. Quantity = packs × pack size.",
        suffix_field="uom",
        calculate="compute_packaging_qty",
        store=True,
        readonly=False,
    )

    # Whether this line's product actually offers a pack level, surfaced on the row so
    # the grid's per-row rules can read it — a M2O serializes only {id, name}, so a rule
    # cannot reach `product_variant__product__packagings` on its own. Non-stored: it
    # follows the product's packaging list, which is master data that moves on its own.
    has_packagings = Boolean(
        default=False,
        calculate="compute_has_packagings",
        store=False,
        description="Has Packagings",
        hint="The product offers at least one packaging.",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    async def create(cls, records):
        """A line added to a CONFIRMED order raises its own delivery demand.

        Confirmation is what turns lines into pickings, so a line arriving afterwards
        would otherwise never reach the warehouse — it sat on the order as demand
        nothing was working on, with the order still reporting itself fully delivered.
        Draft lines are untouched: their delivery is raised wholesale on confirmation.

        Same trusted cross-domain boundary as the quantity cascade above — the
        authorization is the order edit itself, not stock rights for the salesperson.
        """
        lines = await super().create(records)
        await cls._refuse_packs_the_quantity_contradicts(lines)

        with elevate():
            for line in lines:
                await line.fetch_related("order")
                order = line.order
                if not order or order.state != "Confirmed":
                    continue
                if line.display_type != "Product" or not await line._uses_inventory_delivery():
                    continue
                # A line the order excludes from warehouse delivery (a dropship, shipped
                # by the vendor) must not raise a picking here either.
                if line.id in await order._delivery_excluded_line_ids():
                    continue
                # Marks the line's delivered quantity as transfer-owned, exactly as
                # `_create_deliveries` does for the lines present at confirmation.
                if line.delivery_source != "Stock":
                    await line.update(delivery_source="Stock")
                await line._add_delivery_demand(line.quantity)

        return lines

    async def update(cls, records, **vals):
        if "qty_delivered" in vals:
            manual_records = [record for record in records if not record.ctx.get("delivery_sync")]
            for record in manual_records:
                if await record._uses_inventory_delivery():
                    raise UserError("Delivered quantity is updated from inventory transfers for stock-tracked products.")

        # A confirmed stock line's quantity change reflects into its open delivery.
        # Capture the direction now (before the write) and apply it after the value
        # lands. The base guard (SaleOrderLine._guard_quantity_edit) has already
        # ensured any decrease stays at or above the shipped/invoiced floor.
        #   increase → grow the still-open delivery to the new quantity (a second picking
        #              only when nothing open can absorb it)
        #   decrease → shrink the still-open delivery demand to the new quantity
        #              (surgical per-plan re-explode; shipped moves are never touched)
        increases = []
        decreases = []
        if "quantity" in vals:
            for record in records:
                await record.fetch_related("order")
                # A line the order keeps out of warehouse delivery (a dropship, shipped by
                # the vendor) has no picking to grow or shrink — raising one here would pick
                # our own stock to supply goods we never hold. Same exclusion the create
                # path and `_create_deliveries` honour.
                if record.order and record.id in await record.order._delivery_excluded_line_ids():
                    continue
                if record.order and record.order.state == "Confirmed" and await record._uses_inventory_delivery():
                    delta = (vals["quantity"] or 0.0) - record.quantity
                    if delta > 1e-9:
                        increases.append((record, delta))
                    elif delta < -1e-9:
                        decreases.append((record, record.quantity))

        result = await super().update(records, **vals)
        if {"packaging", "packaging_qty", "quantity"} & vals.keys():
            await cls._refuse_packs_the_quantity_contradicts(records)

        # Reflecting a quantity change into the open delivery reads and writes inventory
        # config/documents (TransferType/Transfer/TransferPlan/Bom) the salesperson has no
        # access to. Authorization is the order edit itself (proven at the endpoint), so run
        # the cross-domain cascade elevated — the same trusted-operation boundary as
        # action_confirm's delivery creation, not a per-model ACL grant to sales users.
        with elevate():
            for record, delta in increases:
                await record._add_delivery_demand(delta)
            for record, old_quantity in decreases:
                await record._reduce_open_delivery(old_quantity)
        return result

    async def _add_delivery_demand(self, delta):
        """Add `delta` units of delivery demand for this line on a confirmed order.

        Up-direction mirror of `_reduce_open_delivery`, and the single entry point for
        every way demand grows after confirmation: a quantity increase, and a whole new
        line added to the order.

        The order's still-open delivery is AMENDED where one exists. Growing an order
        means the shipment grows — a customer who adds two units expects one delivery
        for the new total, not a second picking for the increment, and the warehouse
        would otherwise pick, pack and ship the same order twice. Only a picking that
        hasn't started moving (Waiting/Ready) can absorb it; a Done one is shipped and
        an In-Progress one has a picker mid-work, so those keep their contents and the
        increment goes onto a fresh delivery instead — which is also what happens when
        the order has no open picking left at all.
        """
        transfer = await self._amendable_delivery()
        if transfer:
            await self._extend_delivery(transfer, delta)
            return
        await self._create_additive_delivery(delta)

    async def _amendable_delivery(self):
        """This order's open delivery that can still absorb more demand, if any.

        Keyed on the ORDER's pickings rather than this line's, so a line that has no
        plans yet — one added after confirmation — still joins the shipment its
        siblings are on. Oldest first: the original delivery is the one the customer
        and the warehouse already know about.
        """
        Transfer = get_model("Transfer")

        await self.fetch_related("order", "order__warehouse")
        order = self.order
        if not order or not order.warehouse:
            return None

        await order.fetch_related("lines", "lines__transfer_plans")
        seed_ids = {
            plan.transfer_id
            for line in (order.lines or [])
            for plan in (line.transfer_plans or [])
            if plan.transfer_id
        }
        if not seed_ids:
            return None

        candidates = await (
            Transfer.filter(id__in=list(seed_ids), state__in=["Waiting", "Ready"], warehouse=order.warehouse.id)
            .prefetch_related("transfer_type")
            .order_by("id ASC")
            .all()
        )
        for transfer in candidates:
            if transfer.transfer_type and transfer.transfer_type.direction == "Outbound":
                return transfer
        return None

    async def _extend_delivery(self, transfer, delta):
        """Grow this line's demand on an existing open picking by `delta` units.

        A plan this line already has on the picking is bumped rather than duplicated —
        the warehouse reads one row per product, not one per amendment. A new plan is
        exploded so it reserves like the rest of the picking; when auto-reserve is off
        it is left unexploded, matching how the picking was confirmed in the first
        place. Kits explode into components, mirroring the original delivery.
        """
        TransferPlan = get_model("TransferPlan")
        Bom = get_model("Bom")

        await self.fetch_related("product_variant", "product_variant__product", "uom")
        product = self.product_variant.product if self.product_variant else None
        if not product:
            return

        auto_reserve = await get_param("inventory_auto_reserve_on_confirm")

        async def _add(variant_id, quantity, with_uom):
            await transfer.fetch_related("plans")
            existing = next(
                (
                    p for p in (transfer.plans or [])
                    if p.sale_line_id == self.id and p.product_variant_id == variant_id
                ),
                None,
            )
            if existing:
                total = existing.quantity + quantity
                vals = {"quantity": total}
                if with_uom:
                    vals["packaging_qty"] = await self._packs_for(total)
                await existing.update(**vals)
                if auto_reserve is not False:
                    await existing.release_and_re_explode()
                # Demand-driven goods are made or bought to order, so the increment needs
                # its own supply order — re-reserving only finds stock that already exists.
                await transfer.procure_added_demand(existing, quantity)
                return
            plan = await TransferPlan.create(
                transfer=transfer.id,
                product_variant=variant_id,
                quantity=quantity,
                uom=self.uom.id if (with_uom and self.uom) else None,
                sale_line=self.id,
                description=await TransferPlan.demand_description(self.description, self.product_variant),
                packaging=self.packaging_id if with_uom else None,
                packaging_qty=await self._packs_for(quantity) if with_uom else None,
            )
            if auto_reserve is not False:
                await plan[0].explode(allow_partial=True)
            await transfer.procure_added_demand(plan[0], quantity)

        if product.is_kit:
            bom = await Bom.find_bom(product=product.id, product_variant=self.product_variant)
            if not bom:
                return
            components = await bom.get_flattened_components(self.product_variant)
            # Flattened figures are per ONE kit in the kit product's own unit, so the added
            # increment reaches that unit before it multiplies them — see the same
            # conversion in `_create_additive_delivery`.
            kit_delta = await self.product_variant.to_stock_uom(delta, self.uom)
            for variant_id, qty_per_unit in (components or {}).items():
                await _add(variant_id, kit_delta * qty_per_unit, with_uom=False)
        else:
            await _add(self.product_variant.id, delta, with_uom=True)

        # Re-check availability and tell the picker their open quantity moved — the same
        # settle step a shrink performs, so both directions leave the picking coherent.
        await self._settle_resized_delivery(transfer)

    async def _create_additive_delivery(self, delta):
        """Raise a SEPARATE delivery for `delta` extra units on a confirmed line.

        The fallback for `_add_delivery_demand` when the order has no picking that can
        absorb more demand — every existing one is shipped, cancelled, or mid-pick. Kits
        explode into components, mirroring the original delivery.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Bom = get_model("Bom")

        await self.fetch_related("order", "product_variant", "product_variant__product", "uom")
        order = self.order
        if not order:
            return
        await order.fetch_related("warehouse", "delivery_address", "contact", "company")
        warehouse = order.warehouse
        product = self.product_variant.product if self.product_variant else None
        if not warehouse or not product or not (product.track_inventory or product.is_kit):
            return

        transfer_type = (
            await TransferType.filter(direction="Outbound", warehouse=warehouse)
            .prefetch_related("default_source_location")
            .first()
        )
        if not transfer_type:
            return

        contact = order.delivery_address or order.contact
        transfer = await Transfer.create(
            transfer_type=transfer_type.id,
            warehouse=warehouse.id,
            source_location=transfer_type.default_source_location.id if transfer_type.default_source_location else None,
            contact=contact.id if contact else None,
            scheduled_date=order.commitment_date or date.today(),
            origin=order.name,
            # Same link the order-level delivery carries; the chain inherits it from here.
            sale_order=order.id,
            company=order.company.id if order.company else None,
        )

        if product.is_kit:
            bom = await Bom.find_bom(product=product.id, product_variant=self.product_variant)
            if bom:
                components = await bom.get_flattened_components(self.product_variant)
                # The flattened figures are per ONE kit in the kit product's own unit, so the
                # shipped increment has to arrive in that unit before it multiplies them. A
                # line sold by the dozen would otherwise explode by its face value and ship a
                # twelfth of the components. The component plans then carry no `uom` of their
                # own — each quantity is already in its component's stocking unit.
                kit_delta = await self.product_variant.to_stock_uom(delta, self.uom)
                for variant_id, qty_per_unit in (components or {}).items():
                    await TransferPlan.create(
                        transfer=transfer.id,
                        product_variant=variant_id,
                        quantity=kit_delta * qty_per_unit,
                        sale_line=self.id,
                        description=await TransferPlan.demand_description(
                            self.description, self.product_variant
                        ),
                    )
        else:
            # Only the increment ships on this delivery, so its pack count is the
            # increment's — not the line's whole ordered pack count.
            await TransferPlan.create(
                transfer=transfer.id,
                product_variant=self.product_variant.id,
                quantity=delta,
                uom=self.uom.id if self.uom else None,
                sale_line=self.id,
                description=await TransferPlan.demand_description(
                    self.description, self.product_variant
                ),
                packaging=self.packaging_id,
                packaging_qty=await self._packs_for(delta),
            )

        auto_reserve = await get_param("inventory_auto_reserve_on_confirm")
        if auto_reserve is False:
            await transfer.with_ctx(skip_reservation=True).action_confirm()
        else:
            await transfer.action_confirm()

    async def _reduce_open_delivery(self, old_quantity):
        """Shrink this line's still-open delivery demand after its ordered qty dropped.

        Down-direction mirror of `_create_additive_delivery`. The base guard has already
        floored the new quantity at max(delivered, invoiced), so the reduction is
        entirely un-shipped demand. We only touch *adjustable* pickings — Waiting/Ready
        transfers whose demand hasn't started picking; a Done picking is shipped
        (immutable) and an In-Progress one has a picker mid-work, which we leave alone
        and flag via the note rather than yanking it out from under them. Each touched
        plan is surgically re-exploded so its reservations re-sync without disturbing
        other lines that share the transfer. Exploded component demand scales by the
        surviving fraction (components stay in ratio); whole-unit demand strips the
        surplus newest-picking-first, keeping whole units intact.
        """
        SaleOrderLine = get_model("SaleOrderLine")
        await self.fetch_related("product_variant")
        if not self.product_variant:
            return

        # Re-read authoritative post-write figures rather than trusting in-memory state.
        fresh = await SaleOrderLine.filter(id=self.id).first()
        if not fresh:
            return
        delivered = fresh.qty_delivered
        old_open = (old_quantity or 0.0) - delivered
        new_open = max(0.0, fresh.quantity - delivered)
        reduction = old_open - new_open
        if reduction <= 1e-9:
            return  # the open portion didn't actually shrink

        await self.fetch_related("transfer_plans", "transfer_plans__transfer")
        adjustable = [
            p for p in (self.transfer_plans or [])
            if p.transfer and p.transfer.state in ("Waiting", "Ready")
        ]
        current_open = sum(p.quantity for p in adjustable)
        if current_open <= 1e-9:
            return  # nothing safe to shrink (all shipped or mid-pick) — leave it as-is

        # Drop as much of the reduction as the adjustable demand can absorb; any
        # remainder stays on mid-pick/shipped pickings (the picker learns via the note).
        remove = min(reduction, current_open)
        keep = {}
        # Ask the ROWS what shape they are, not the product's current `is_kit`. These plans
        # were materialized at confirm time under whatever the declaration was then, and the
        # flag is free to change afterwards — reading it here would apply whole-unit shrinking
        # to component rows (stripping a screw's demand as if it were a finished unit) on any
        # order that outlived the flip. An exploded plan names a component variant, never the
        # line's own; a self-referencing bill is already refused, so the two never collide.
        exploded = any(p.product_variant_id != self.product_variant_id for p in adjustable)
        if exploded:
            # Components must stay in ratio, so every row shrinks by the same fraction.
            fraction = (current_open - remove) / current_open
            for p in adjustable:
                keep[p.id] = p.quantity * fraction
        else:
            left = remove
            for p in sorted(adjustable, key=lambda x: x.id, reverse=True):
                take = min(p.quantity, left)
                keep[p.id] = p.quantity - take
                left -= take

        affected = {}
        for p in adjustable:
            target = keep.get(p.id, p.quantity)
            if abs(target - p.quantity) < 1e-9:
                continue
            affected.setdefault(p.transfer.id, p.transfer)
            if target <= 1e-9:
                await self._remove_transfer_plan(p)
            else:
                await p.update(quantity=target)
                await p.release_and_re_explode()

        for transfer in affected.values():
            await self._settle_resized_delivery(transfer)

    async def _remove_transfer_plan(self, plan):
        """Drop a plan whose demand fell to zero: release its reservations, delete its
        exploded lines, then the plan itself."""
        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(transfer_plan=plan).all()
        for line in lines:
            await line.fetch_related("reservation")
            if line.reservation and line.reservation.state in ("Reserved", "Partially Consumed"):
                await line.reservation.release()
        if lines:
            await TransferLine.delete(lines)
        await plan.delete()

    async def _settle_resized_delivery(self, transfer):
        """Finalise a resized picking: cancel it outright if it now carries no demand at
        all, otherwise refresh its reserved/Ready state; then note the assigned picker."""
        await transfer.fetch_related("plans")
        remaining = sum(p.quantity for p in (transfer.plans or []))
        if remaining <= 1e-9:
            await transfer.action_cancel()
            await self._notify_picking_resized(transfer, cancelled=True)
            return
        await transfer._check_availability()
        await transfer.save()
        await self._notify_picking_resized(transfer, cancelled=False)

    async def _notify_picking_resized(self, transfer, cancelled):
        """Post an internal note on the picking so its assigned warehouse user learns the
        open quantity changed — an FYI that @-mentions them, not an Activity/to-do. When
        the picking is unassigned the note still lands on its timeline, just without a
        personal ping. Skipped in a userless (job/system) context — a note needs an author.
        """
        Message = get_model("Message")
        User = get_model("User")
        await self.fetch_related("order", "product_variant")
        await transfer.fetch_related("assigned_to")

        user = await get_current_user(self)
        if not user:
            return
        await user.fetch_related("contact")
        if not user.contact:
            return

        order_name = self.order.name if self.order else ""
        product = self.product_variant.name if self.product_variant else t("this line")
        if cancelled:
            body = t(
                "Delivery no longer needed for {product}: the quantity on {order} was "
                "reduced to what has already shipped, so this picking was cancelled.",
                product=product, order=order_name,
            )
        else:
            body = t(
                "Open quantity changed for {product} following a reduction on {order}. "
                "Please re-check this picking.",
                product=product, order=order_name,
            )
        if transfer.assigned_to:
            body = f"{body} @[{transfer.assigned_to.id}]"

        await Message.create_message(
            body=body,
            subject=t("Delivery quantity changed"),
            author=user.contact,
            message_type="Note",
            model="Transfer",
            document=transfer.id,
            contacts=[],
            attachments=[],
        )

    @Model.calculate(
        "product_variant",
        "product_variant__product",
        "product_variant__product__track_inventory",
        "product_variant__product__is_kit",
    )
    async def compute_delivery_auto_tracked(self):
        for record in self:
            record.delivery_auto_tracked = await record._uses_inventory_delivery()

    async def _uses_inventory_delivery(self):
        await self.fetch_related("product_variant", "product_variant__product")
        if not self.product_variant or not self.product_variant.product:
            return False
        product = self.product_variant.product
        return bool(product.track_inventory or product.is_kit)

    @Model.calculate(
        "product_variant",
        "quantity",
        "uom",
        "order",
        "order__warehouse",
        "display_type",
    )
    async def compute_stock_status(self):
        """Per-line stock availability preview for quotes.

        For each stock-tracked product line, resolve free-to-promise quantity at
        the order's warehouse and — when the line can't be fully covered — the
        earliest expected supply date. Batched across the recordset so a quote with
        many lines doesn't fan out into a query storm. Non-product lines
        (sections/notes) and non-tracked products (services) are left blank.

        Elevated: a salesperson viewing a quote triggers this on every stock line, but
        it reads inventory internals (StockLevel/StockReservation/TransferPlan/TransferLine)
        the salesperson has no ACL on and never selects from — it's a read-only derived
        indicator, not a picker. Company isolation is preserved by scoping every read to the
        order's own warehouse, so elevation only lifts the model-level read gate, not the
        multi-company boundary. (Warehouse/Route, which the user actually picks, are granted
        as real read ACL by this bridge instead.)

        Per-record work stays inline in the `for record in self` iteration — it must NOT be
        factored into a helper called as `self._helper()`. Inside a compute `self` is the whole
        recordset, but a model method accessed on it delegates to `self[0]` (RecordList's
        single-record convenience), so a helper that re-iterates `self` would run on the first
        record only. (Arg-only helpers like `self._warehouse_stock(variant, warehouse)` below
        are unaffected: they use only their arguments and ignore which record they bind to.)
        """
        with elevate():
            # Reset everyone to the neutral (blank) state first.
            for record in self:
                record.stock_status = None
                record.stock_summary = None

            candidates = [r for r in self if r.display_type == "Product"]
            if not candidates:
                return

            await RecordList(candidates).fetch_related(
                "product_variant",
                "product_variant__product",
                "product_variant__product__uom",
                "uom",
                "order",
                "order__warehouse",
            )

            work = []
            variant_ids = set()
            warehouses = {}
            for record in candidates:
                variant = record.product_variant
                order = record.order
                if not variant or not order or not order.warehouse:
                    continue
                product = variant.product
                if not product or not (product.track_inventory or product.is_kit):
                    continue
                work.append(record)
                variant_ids.add(variant.id)
                warehouses[order.warehouse.id] = order.warehouse
            if not work:
                return

            # Earliest expected supply date per variant. The resolver is a separate
            # overridable method so sale_mrp can fold in Manufacturing Orders (whose
            # finished goods aren't modelled as a pending receipt transfer). Incoming
            # quantity is transfer-based (receipts/internal into the warehouse).
            supply_dates = {}
            incoming_qty = {}
            for warehouse in warehouses.values():
                dates = await self._stock_supply_dates(list(variant_ids), warehouse)
                for vid, when in dates.items():
                    if when and (vid not in supply_dates or when < supply_dates[vid]):
                        supply_dates[vid] = when
                for vid, qty in (await self._warehouse_incoming(list(variant_ids), warehouse)).items():
                    incoming_qty[vid] = incoming_qty.get(vid, 0.0) + qty

            # Naming the warehouse only tells the reader something when there is more
            # than one to choose between — with multi-warehouse off the whole company
            # ships from one, and the row is the same text on every line of every order.
            # Same signal the order's own Warehouse field is gated on.
            multi_warehouse = bool(
                await get_model("Configuration").get_config("inventory_use_multi_warehouses")
            )

            # Resolve every line's stock up front, one batch per warehouse, so the loop
            # below is pure arithmetic. Keyed by (variant, warehouse) because two lines
            # of the same product can ship from different warehouses.
            stock_cache = {}
            for warehouse in warehouses.values():
                wanted = {
                    record.product_variant.id: record.product_variant
                    for record in work
                    if record.order.warehouse.id == warehouse.id
                }
                for vid, figures in (
                    await self._warehouse_stock_map(list(wanted.values()), warehouse)
                ).items():
                    stock_cache[(vid, warehouse.id)] = figures

            for record in work:
                variant = record.product_variant
                warehouse = record.order.warehouse
                on_hand_base, reserved_base = stock_cache.get((variant.id, warehouse.id), (0.0, 0.0))
                available_base = on_hand_base - reserved_base
                incoming_base = incoming_qty.get(variant.id, 0.0)

                product = variant.product
                base_uom = product.uom
                line_uom = record.uom or base_uom

                # Compare in the product's base (stock) unit; report figures in the
                # line's unit so they line up with the quantity column.
                need_base = record.quantity
                if line_uom and base_uom and line_uom.id != base_uom.id:
                    need_base = await line_uom.convert(record.quantity, base_uom)
                    on_hand = await base_uom.convert(on_hand_base, line_uom)
                    reserved = await base_uom.convert(reserved_base, line_uom)
                    available = await base_uom.convert(available_base, line_uom)
                    incoming = await base_uom.convert(incoming_base, line_uom)
                else:
                    on_hand, reserved, available, incoming = (
                        on_hand_base, reserved_base, available_base, incoming_base,
                    )

                if available_base <= 0:
                    status = "Out of Stock"
                elif available_base + 1e-9 >= need_base:
                    status = "In Stock"
                else:
                    status = "Partial"
                record.stock_status = status

                # ETA only matters when the line can't be fully served from stock.
                forecast = supply_dates.get(variant.id) if status != "In Stock" else None
                rows = [
                    {"label": "Available", "value": round(available, 2)},
                    {"label": "On hand", "value": round(on_hand, 2)},
                    {"label": "Reserved", "value": round(reserved, 2)},
                ]
                if incoming > 0:
                    rows.append({"label": "Incoming", "value": round(incoming, 2)})
                if forecast:
                    rows.append({"label": "Expected", "value": forecast.isoformat(), "type": "date"})
                if multi_warehouse:
                    rows.append({"label": "Warehouse", "value": warehouse.name})
                record.stock_summary = {
                    "status": status,
                    "color": _STOCK_STATUS_COLORS.get(status, "gray"),
                    "uom": line_uom.name if line_uom else None,
                    "rows": rows,
                }

    async def _warehouse_stock_map(self, variants, warehouse):
        """``{variant_id: (on_hand, reserved)}`` for `variants` at `warehouse` — the
        batched form of `_warehouse_stock`, in the products' base unit.

        Two grouped queries for the whole grid instead of three per distinct product:
        the per-line form made a thirty-product order ninety round-trips just to draw
        an availability dot. On-hand and the reservation pair are separate queries
        because they aggregate different tables; reserved and consumed share a filter
        and so share a query.

        Kits hold no stock of their own (see `_warehouse_stock`), so they still resolve
        one at a time — there are rarely many on an order, and each needs its own
        virtual-availability walk.
        """
        result = {}
        stocked = []
        for variant in variants:
            product = variant.product
            if product and product.is_kit:
                result[variant.id] = await self._warehouse_stock(variant, warehouse)
            else:
                stocked.append(variant)
        if not stocked:
            return result

        ids = [v.id for v in stocked]
        for vid in ids:
            result[vid] = (0.0, 0.0)

        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        on_hand_rows = await (
            StockLevel.filter(
                product_variant__in=ids,
                location__warehouse=warehouse,
                location__location_type="Storage",
            )
            .order_by()
            .annotate(on_hand=Sum("quantity"))
            .group_by("product_variant__id")
            .all()
        )
        reserved_rows = await (
            StockReservation.filter(
                product_variant__in=ids,
                state__in=["Reserved", "Partially Consumed"],
                stock_level__location__warehouse=warehouse,
                stock_level__location__location_type="Storage",
            )
            .order_by()
            .annotate(reserved=Sum("quantity"), consumed=Sum("quantity_consumed"))
            .group_by("product_variant__id")
            .all()
        )

        on_hand_by_variant = {r["product_variant__id"]: r.get("on_hand") or 0.0 for r in on_hand_rows}
        for row in reserved_rows:
            vid = row["product_variant__id"]
            outstanding = (row.get("reserved") or 0.0) - (row.get("consumed") or 0.0)
            result[vid] = (on_hand_by_variant.pop(vid, 0.0), max(0.0, outstanding))
        for vid, on_hand in on_hand_by_variant.items():
            result[vid] = (on_hand, 0.0)
        return result

    async def _warehouse_stock(self, variant, warehouse):
        """(on_hand, reserved) for a variant at a warehouse, in the product's base
        unit: on-hand across the warehouse's storage locations and the live
        reservations sitting on that stock. Free-to-promise = on_hand − reserved.

        Kits hold no stock of their own — their availability is virtual (component
        explosion). A warehouse-scoped kit figure needs a per-warehouse component
        walk; until that exists, fall back to the variant's global virtual
        availability (still a useful signal, just not warehouse-scoped), reported
        as on-hand with nothing reserved.
        """
        product = variant.product
        if product and product.is_kit:
            await RecordList([variant]).hydrate_calculated_fields(only_fields={"qty_available"})
            return (variant.qty_available, 0.0)

        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        on_hand = (
            await StockLevel.filter(
                product_variant=variant,
                location__warehouse=warehouse,
                location__location_type="Storage",
            ).sum("quantity")
            or 0.0
        )
        reserved = (
            await StockReservation.filter(
                product_variant=variant,
                state__in=["Reserved", "Partially Consumed"],
                stock_level__location__warehouse=warehouse,
                stock_level__location__location_type="Storage",
            ).sum("quantity")
            or 0.0
        )
        consumed = (
            await StockReservation.filter(
                product_variant=variant,
                state__in=["Reserved", "Partially Consumed"],
                stock_level__location__warehouse=warehouse,
                stock_level__location__location_type="Storage",
            ).sum("quantity_consumed")
            or 0.0
        )
        return (on_hand, max(0.0, reserved - consumed))

    async def _warehouse_incoming(self, variant_ids, warehouse):
        """Pending incoming quantity per variant into ``warehouse`` (product base
        unit) — receipts/internal-in demand net of what's already been received.
        Returns ``{variant_id: qty}``; variants with no open supply are absent.
        """
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        pending_states = ["Draft", "Waiting", "Ready", "In Progress"]
        move_types = ["Receipt", "Internal"]

        # Two stored columns per row and nothing else: the variant is read as an FK id and
        # the rows' own computed fields are left alone. Hydrating them would derive a
        # shortfall, an exploded quantity and a done quantity for every pending plan in the
        # warehouse just to add up a quantity — the cascade that made one sale line's stock
        # indicator cost dozens of queries.
        result = {}
        plans = await (
            TransferPlan.filter(
                product_variant__in=list(variant_ids),
                transfer__state__in=pending_states,
                transfer__transfer_type__move_type__in=move_types,
                transfer__dest_location__warehouse=warehouse,
            )
            .skip_calculated_fields()
            .with_fields("product_variant", "quantity")
            .all()
        )
        for plan in plans:
            vid = plan.product_variant_id
            if vid:
                result[vid] = result.get(vid, 0.0) + plan.quantity

        lines = await (
            TransferLine.filter(
                product_variant__in=list(variant_ids),
                transfer__state__in=pending_states,
                transfer__transfer_type__move_type__in=move_types,
                transfer__dest_location__warehouse=warehouse,
            )
            .skip_calculated_fields()
            .with_fields("product_variant", "done_qty")
            .all()
        )
        for line in lines:
            vid = line.product_variant_id
            if vid:
                result[vid] = result.get(vid, 0.0) - line.done_qty

        return {vid: qty for vid, qty in result.items() if qty > 1e-9}

    async def _stock_supply_dates(self, variant_ids, warehouse):
        """Earliest expected availability date per variant from pending incoming
        supply into ``warehouse``.

        Base implementation covers supply modelled as an incoming transfer —
        purchase receipts (the receipt carries the vendor's expected date) and
        inter-warehouse/internal moves — keyed off the transfer's scheduled date.
        Overridable: sale_mrp extends it with Manufacturing Orders.

        Returns ``{variant_id: date}``; variants with no open supply are absent.
        """
        TransferPlan = get_model("TransferPlan")
        pending_states = ["Draft", "Waiting", "Ready", "In Progress"]

        # Scope to supply arriving at THIS warehouse via the transfer's destination
        # (the header carries it — receipt plans don't set their own dest_location).
        # Stored columns only, variant read as an FK id — see `_warehouse_incoming` for why
        # these rows must not hydrate their own computed fields.
        plans = await (
            TransferPlan.filter(
                product_variant__in=list(variant_ids),
                transfer__state__in=pending_states,
                transfer__transfer_type__move_type__in=["Receipt", "Internal"],
                transfer__dest_location__warehouse=warehouse,
            )
            .prefetch_related("transfer")
            .skip_calculated_fields()
            .all()
        )

        result = {}
        for plan in plans:
            transfer = plan.transfer
            when = transfer.scheduled_date if transfer else None
            if not when:
                continue
            when = when.date() if isinstance(when, datetime) else when
            vid = plan.product_variant_id
            if vid and (vid not in result or when < result[vid]):
                result[vid] = when
        return result

    async def delivered_unit_cost(self):
        """What one unit (in the product's stock unit) shipped on this line cost the books.

        Σ value issued / Σ quantity issued over the delivery layers of this line's own
        transfers — rounding cents and anything carried out with the goods included. The one
        answer to "what did this sale's goods cost": deferred-COGS recognition matches it to
        revenue, a customer return re-enters stock at it, and the line's own `cost` reports
        it once shipped. None when nothing has shipped.
        """
        if not isinstance(self.id, int):
            return None
        delivered = (await self._delivered_unit_costs()).get(self.id)
        return delivered[0] if delivered else None

    async def _delivered_unit_costs(self):
        """{line id: (unit cost in the books' currency and the product's stock unit, the
        layers' currency id)} for the lines of this page that have shipped — two queries for
        the whole page, however many lines it holds."""
        lines = [
            line for line in self
            if isinstance(line.id, int) and line.id > 0 and line.product_variant_id
        ]
        if not lines:
            return {}
        TransferPlan = get_model("TransferPlan")
        CostLayer = get_model("CostLayer")
        # Elevated: the books' own ledger, read to report a figure on a line the caller can
        # already see — a salesperson holds no grant on cost layers and needs none.
        with elevate():
            plans = await TransferPlan.filter(
                sale_line__in=[line.id for line in lines]
            ).values_list("sale_line", "transfer").all()
            transfers_of = {}
            for sale_line_id, transfer_id in plans:
                if transfer_id:
                    transfers_of.setdefault(sale_line_id, set()).add(transfer_id)
            all_transfers = set().union(*transfers_of.values()) if transfers_of else set()
            if not all_transfers:
                return {}
            layers = await CostLayer.filter(
                transfer__in=list(all_transfers), move_type="Delivery"
            ).values_list("transfer", "product_variant", "quantity", "total_cost", "currency").all()
        result = {}
        for line in lines:
            transfers = transfers_of.get(line.id)
            if not transfers:
                continue
            mine = [
                row for row in layers
                if row[0] in transfers and row[1] == line.product_variant_id
            ]
            unit_cost = CostLayer.issued_unit_cost([(q, v) for _, _, q, v, _ in mine])
            if unit_cost is not None:
                result[line.id] = (unit_cost, next((c for *_, c in mine if c), None))
        return result

    async def _actual_unit_costs(self):
        """What the shipped goods cost, put in the order's currency and the line's unit.

        The books hold it in the company's currency per the product's stock unit; the line
        reports per ITS unit in the ORDER's currency, the same terms as its price.
        """
        from fullfinity.engine.currency_convert import amount_in

        result = await super()._actual_unit_costs()
        delivered = await self._delivered_unit_costs()
        if not delivered:
            return result
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom",
            "uom", "order", "order__currency",
        )
        for line in self:
            if line.id not in delivered:
                continue
            unit_cost, currency_id = delivered[line.id]
            product = line.product_variant.product if line.product_variant else None
            unit_cost *= self._unit_ratio(product.uom if product else None, line.uom)
            order = line.order
            result[line.id] = await amount_in(
                unit_cost,
                currency_id,
                order.currency if order else None,
                company_id=order.company_id if order else None,
            )
        return result

    async def compute_qty_delivered(self):
        """Compute *net* delivered quantity from stock moves.

        Delivered is a view of the move ledger, signed by direction: an outbound
        delivery move adds to delivered, an inbound *return* move (customer ->
        stock) subtracts from it. So a confirmed, received return nets delivered
        down automatically — no separate counter, floored at 0 (you can never
        net below zero; you cannot return more than the customer holds).

        For kit products, uses ratio-based computation:
        qty_delivered = floor(min(component_done / kit_component_qty)) across all components.

        For regular products, sums signed done_qty from completed transfer lines.
        """
        for record in self:
            await record.fetch_related("product_variant")
            if record.product_variant:
                await record.product_variant.fetch_related("product")
                product = record.product_variant.product
                if product and not product.track_inventory and not product.is_kit:
                    continue
                if product and product.is_kit:
                    record.qty_delivered = await record._compute_kit_qty_delivered(product)
                    continue

            # Standard computation for non-kit products. Read the transfer directly
            # (not the non-stored transfer_state related field, which isn't resolved
            # here) so a just-validated transfer's Done state and direction are seen.
            await record.fetch_related("move_lines__transfer", "move_lines__transfer__transfer_type")

            total_delivered = 0.0
            for move in record.move_lines or []:
                transfer = move.transfer
                if not transfer or transfer.state != "Done":
                    continue
                total_delivered += record._move_delivery_sign(move) * move.done_qty

            record.qty_delivered = max(0.0, total_delivered)

    def _move_delivery_sign(self, move):
        """+1 for an outbound delivery move, -1 for an inbound return move.

        A return transfer brings goods back from the customer (Inbound), so its
        done quantity nets the delivered figure down. Everything else (Outbound
        deliveries, and the Internal/unset fallback) counts as a delivery.
        Assumes move.transfer and move.transfer.transfer_type are prefetched.
        """
        transfer = move.transfer
        transfer_type = transfer.transfer_type if transfer else None
        if transfer_type and transfer_type.direction == "Inbound":
            return -1.0
        return 1.0

    async def _compute_kit_qty_delivered(self, product):
        """Compute delivered qty for a kit sale line using component ratios.

        Uses recursive BOM flattening to handle nested kits. For each leaf
        component, calculates how many complete kits worth have been delivered,
        then takes the minimum across all components.

        Example: Kit has BOM qty=1, components: 2x A + 3x B, sale qty = 5
          - 10x A delivered, 12x B delivered
          - Ratio A: 10/2 = 5.0, Ratio B: 12/3 = 4.0
          - qty_delivered = min(5.0, 4.0) = 4
        """
        env = env_ctx.get()
        Bom = get_model("Bom")

        bom = await Bom.find_bom(product=product.id, product_variant=self.product_variant)

        if not bom:
            return 0.0

        components = await bom.get_flattened_components(self.product_variant)

        if not components:
            return 0.0

        await self.fetch_related(
            "move_lines", "move_lines__transfer", "move_lines__transfer__transfer_type"
        )

        # Build a map of component_variant_id -> net done_qty from move_lines.
        # Return (inbound) moves subtract, mirroring the standard signed path so a
        # returned kit component nets the kit's delivered count down.
        component_done = {}
        for move in self.move_lines or []:
            transfer = move.transfer
            if not transfer or transfer.state != "Done":
                continue
            await move.fetch_related("product_variant")
            vid = move.product_variant.id if move.product_variant else None
            if vid:
                signed = self._move_delivery_sign(move) * move.done_qty
                component_done[vid] = component_done.get(vid, 0) + signed

        # Calculate the minimum ratio across all flattened components
        min_ratio = float("inf")
        for variant_id, qty_per_unit in components.items():
            if qty_per_unit <= 0:
                continue
            done = component_done.get(variant_id, 0)
            ratio = done / qty_per_unit
            min_ratio = min(min_ratio, ratio)

        if min_ratio == float("inf"):
            return 0.0

        return max(0, math.floor(min_ratio))

    # =========================================================================
    # PACKAGING
    # =========================================================================


    @Model.calculate("product_variant")
    async def compute_has_packagings(self):
        """One query for the whole grid, not one per line.

        A hundred-line order reading this per record would be a hundred counts on every
        read of the list, so the products are gathered once and asked together.
        """
        records = list(self)
        for record in records:
            record.has_packagings = False

        variants = [r.product_variant_id for r in records if r.product_variant_id]
        if not variants:
            return

        # Two stored columns per row and nothing else, on both reads. A bare `.all()`
        # hydrates every calculated field and relation of the variant AND its product —
        # tags, routes, sale/purchase taxes, packagings, attachments, attribute values —
        # so asking twelve lines whether their product offers a pack cost dozens of
        # queries. Same cascade, same guard as `_warehouse_incoming` below.
        ProductVariant = get_model("ProductVariant")
        rows = await (
            ProductVariant.filter(id__in=variants)
            .skip_calculated_fields()
            .with_fields("product")
            .all()
        )
        product_by_variant = {v.id: v.product_id for v in rows}
        products = {pid for pid in product_by_variant.values() if pid}
        if not products:
            return

        ProductPackaging = get_model("ProductPackaging")
        packs = await (
            ProductPackaging.filter(Q(product__in=list(products)) & Q(active=True))
            .skip_calculated_fields()
            .with_fields("product", "product_variant")
            .all()
        )
        # A pack tied to another variant is not this line's to offer.
        offered = set()
        for pack in packs:
            offered.add((pack.product_id, pack.product_variant_id))

        for record in records:
            product_id = product_by_variant.get(record.product_variant_id)
            if not product_id:
                continue
            record.has_packagings = any(
                pid == product_id and (vid is None or vid == record.product_variant_id)
                for pid, vid in offered
            )

    async def _packs_for(self, quantity):
        """The pack count `quantity` units represent on this line's packaging, or 0."""
        if not self.packaging_id:
            return 0.0
        await self.fetch_related("packaging")
        pack_size = self.packaging.qty
        return (quantity or 0.0) / pack_size if pack_size else 0.0

    @Model.calculate("packaging", "quantity")
    async def compute_packaging_qty(self):
        """How many packs the ordered quantity is — so the two never disagree, however the
        quantity was written."""
        await self.fetch_related("packaging")
        for record in self:
            record.packaging_qty = await record._packs_for(record.quantity)

    @Model.ui_effect("packaging")
    async def on_sale_packaging_pick(self):
        """Choosing a pack orders at least one of them.

        The pack count follows the quantity on its own, so a line of 1 unit would read as
        1/12 of a case — making the user type the number they already implied by picking a
        case. A line already holding a pack or more keeps its quantity.
        """
        if not self.packaging:
            return
        await self._align_uom_to_pack()
        if await self._packs_for(self.quantity) < 1.0:
            self.packaging_qty = 1.0
            await self.on_sale_packaging_change()

    @Model.ui_effect("packaging_qty")
    async def on_sale_packaging_change(self):
        """Multiply a typed pack count out into the ordered quantity.

        Left a form effect on purpose: quantity is the line's contract and the pack count
        is derived FROM it (`compute_packaging_qty`), so the reverse direction cannot also
        be a dependency without a cycle. Everywhere but the form, a caller states the
        quantity; a pack count it contradicts is refused at save.

        Re-prices through the base quantity effect so tiered pricelists see the
        real quantity — entering "4 cases" has to price identically to entering 48.
        """
        if not self.packaging:
            return
        await self.fetch_related("packaging")
        # A pack is a count of the product's own unit, so the line is put back on that
        # unit before multiplying — otherwise 12 packs on a line left in Dozens would
        # quietly mean 144 each.
        await self._align_uom_to_pack()
        self.quantity = (self.packaging.qty or 1.0) * self.packaging_qty
        await self.on_quantity_change()

    async def _align_uom_to_pack(self):
        """Put the line on the product's own unit, which is the unit a pack counts in."""
        if not self.product_variant_id:
            return
        await self.fetch_related("product_variant", "product_variant__product")
        product = self.product_variant.product
        if not product:
            return
        await product.fetch_related("uom")
        if product.uom and self.uom_id != product.uom.id:
            self.uom = product.uom

    @Model.ui_effect("product_variant")
    async def on_sale_product_clear_packaging(self):
        """A pack level belongs to one product — it cannot survive a product change."""
        self.packaging = None
        self.packaging_qty = 0.0

    @Model.ui_effect("product_variant")
    async def on_sale_product_clear_procurement(self):
        """Changing the product clears the line's Procurement override.

        This field is an OVERRIDE, and blank is its normal state: blank means "follow the
        product", which is resolved live at consumption
        (`Transfer._plan_procurement_trigger`). The placeholder on the cell says so.

        It used to be FILLED here instead — the product's setting copied onto the line on
        selection, to make the effective behaviour visible in the grid. That copy is a
        snapshot, and a stored value WINS over the product forever, so it had two failure
        modes that cost real orders:

        * Changing a product's Procurement stopped affecting any existing quote or order.
          Every line already carried a copy of the old answer.
        * Whatever value was read at selection time was frozen in, including a stale one.
          Three orders were written "To Stock" — reserving stock and raising no purchase —
          minutes after their product had been set to "To Order", because the copy was
          taken from a stale read that a restart later cleared.

        Visibility was worth having and is not worth a frozen snapshot; the placeholder
        carries it instead. A value here is now always a human's choice.
        """
        self.procurement = None

    async def _refuse_packs_the_quantity_contradicts(cls, lines):
        """A pack count the quantity contradicts is refused, not stored.

        The quantity is what is delivered and invoiced; the pack count only restates it (and
        is derived from it unless the caller states one). A line arriving with "4 cases" and
        no quantity would otherwise be stored as 4 cases that are 1 unit — and ship 1 unit.
        Checked after the write, once the pack count has been derived: a `@Model.validate`
        runs before a create's computes, so it would read every derived count as 0.
        """
        for line in lines:
            if not line.packaging_id:
                continue
            await line.fetch_related("packaging")
            pack_size = line.packaging.qty
            if not pack_size:
                continue
            # The pack count is stored to 3 decimals, so allow that much rounding.
            if abs(line.packaging_qty * pack_size - line.quantity) > 0.001 * pack_size + 1e-9:
                raise ValidationError(
                    t(
                        "{packs:g} × {name} is {units:g}, but the quantity is {quantity:g}. "
                        "Give the quantity — the number of packs follows from it.",
                        packs=line.packaging_qty,
                        name=line.packaging.name,
                        units=line.packaging_qty * pack_size,
                        quantity=line.quantity,
                    )
                )

    @Model.validate("packaging", "product_variant")
    async def validate_sale_packaging_product(self):
        """The chosen pack must belong to this line's product (and variant, if it names one)."""
        if not self.packaging_id or not self.product_variant_id:
            return
        await self.fetch_related("packaging", "product_variant")
        if self.packaging.product_id != self.product_variant.product_id:
            raise ValidationError(
                t("Packaging '{name}' belongs to a different product.", name=self.packaging.name)
            )
        if self.packaging.product_variant_id and self.packaging.product_variant_id != self.product_variant_id:
            raise ValidationError(
                t("Packaging '{name}' belongs to a different variant.", name=self.packaging.name)
            )
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if product:
            await product.fetch_related("uom")
            if product.uom and self.uom_id and self.uom_id != product.uom.id:
                raise ValidationError(
                    t(
                        "A line ordered in packs is measured in {uom} — the unit the pack counts in.",
                        uom=product.uom.name,
                    )
                )
