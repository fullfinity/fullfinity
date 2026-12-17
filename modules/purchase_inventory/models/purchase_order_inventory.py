# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError


class PurchaseOrderInventory(Model):
    """Extension of PurchaseOrder to add inventory/receipt integration."""

    __inherit__ = "PurchaseOrder"

    # === Operation Type ===
    operation_type = ManyToOne(
        "TransferType",
        related_name="purchase_orders",
        description="Operation Type",
        on_delete="SET NULL",
        hint="Receipt or Dropship operation type",
        default=lambda self: self._default_operation_type(),
        filter="Q(move_type__in=['Receipt', 'Dropship'])",
    )

    # === Receipt Status (Computed) ===
    receipt_status = Selection(
        choices=["Nothing to Receive", "To Receive", "Partially Received", "Fully Received"],
        description="Receipt Status",
        calculate="compute_receipt_status",
        track=True,
        store=True,
        clone=False,
    )

    # === Closing Short ===
    # Set by `action_close_short`: the order finished with less than was ordered, because
    # the vendor will not deliver the rest. From then on what ARRIVED is the whole of the
    # receivable lines' commitment — what the vendor may bill, and what the order reads as
    # complete against — while `quantity` keeps saying what was asked for.
    closed_short = Boolean(
        default=False,
        description="Closed Short",
        readonly=True,
        clone=False,
        track=True,
        hint="Finished with what arrived: the quantities still outstanding were cancelled.",
    )

    # === Related Documents (Computed) ===
    receipts_count = Integer(
        description="Receipts Count",
        calculate="compute_receipts_count",
        store=False,
    )

    # =========================================================================
    # LIFECYCLE
    # =========================================================================

    async def _default_operation_type(self):
        """First Receipt transfer type OF THE ORDER'S COMPANY — resolved at form-open so a
        new PO shows its operation type immediately rather than blank-until-save.

        Must be company-scoped: an unfiltered ``first()`` returns My Company's receipt type,
        whose warehouse then lands on a PO raised for another company and is refused by the
        same-company reference check. Prefer the order's own company (from create vals or an
        existing record); fall back to the user's, then to any type."""
        TransferType = get_model("TransferType")
        company = None
        if self.company_id:
            await self.fetch_related("company")
            company = self.company
        if not company:
            company = await get_user_company(self)
        # Elevated: which operation receives this company's purchases is warehouse
        # configuration. A buyer without the Inventory app could not create an order, an
        # agreement's order or a tender's because reading it as them was refused.
        base = TransferType.filter(move_type="Receipt")
        receipt_type = None
        with elevate():
            if company:
                receipt_type = await base.filter(warehouse__company=company).order_by("id ASC").first()
            if not receipt_type:
                receipt_type = await base.order_by("id ASC").first()
        return receipt_type.id if receipt_type else None

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    # Re-register compute_bill_status with the extra `lines__qty_received`
    # dependency so that bill status refreshes when receipts post. The actual
    # per-record logic lives on base PurchaseOrder (`_recompute_bill_status`)
    # and asks each line for its billable quantity, which the inventory bridge
    # answers from the receipt ledger (PurchaseOrderLineInventory.billable_qty).
    # We call that helper rather than `super().compute_bill_status()` because
    # the engine invokes compute methods with a RecordList as `self`, which
    # zero-arg `super()` cannot bind to.
    @Model.calculate(
        "lines",
        "lines__qty_billed",
        "lines__quantity",
        "lines__qty_received",
        "lines__product_variant__product__bill_policy",
        "bill_policy",
        "state",
        "closed_short",
    )
    async def compute_bill_status(self):
        for record in self:
            await record._recompute_bill_status()

    @Model.calculate("lines", "lines__qty_received", "lines__quantity", "state")
    async def compute_receipt_status(self):
        """Compute receipt status based on lines."""
        for record in self:
            if record.state not in ["Purchase Order", "Done"]:
                record.receipt_status = "Nothing to Receive"
                continue


            total_qty = 0.0
            total_received = 0.0
            has_receivable = False

            for line in record.lines or []:
                if line.display_type != "Product":
                    continue
                if line.product_variant:
                    await line.fetch_related("product_variant")
                    await line.product_variant.fetch_related("product")
                    product = line.product_variant.product
                    is_kit = product and product.is_kit
                    if product and (product.track_inventory or is_kit):
                        has_receivable = True
                        total_qty += line.quantity
                        total_received += line.qty_received

            if not has_receivable:
                record.receipt_status = "Nothing to Receive"
            elif total_received <= 0:
                record.receipt_status = "To Receive"
            elif total_received < total_qty:
                record.receipt_status = "Partially Received"
            else:
                record.receipt_status = "Fully Received"

    @Model.calculate("lines", "lines__move_lines")
    async def compute_receipts_count(self):
        """Count related receipt orders — the whole chain, not just the dock leg.

        Derived from the transfer-line -> purchase-order-line FK
        (TransferLine.purchase_line), not by matching the free-text `origin`
        string against the order name. `origin` remains a human-readable label.

        A multi-step reception carries that FK on the dock receipt alone (see
        `Transfer.chain_transfer_ids` for why it must), so the raw FK set counts 1 for a
        receive → inspect → store flow. Expanding through the chain reports every leg.
        """
        by_order = await _receipt_ids_for_orders([record for record in self if record.id])
        for record in self:
            record.receipts_count = len(by_order.get(record.id, ())) if record.id else 0

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def action_confirm(self):
        """Override to create receipts after confirmation."""
        # Confirming a PO cascades into inventory: create the receipt Transfer/plans and
        # recompute receipt status — models the purchasing user has no access to. Same
        # trusted-operation boundary as sale confirm; elevate the whole override.
        with elevate():
            result = await super().action_confirm()
            await self._create_receipts()

        return result

    async def action_cancel(self):
        """Override to cancel receipts when order is cancelled."""
        await self._queue_replenishment_refresh()
        # Refuse BEFORE tearing anything down: the receipts must survive a cancel the order
        # itself turns out not to allow.
        await self._assert_cancellable()
        # Tearing down the linked receipt Transfers is a cross-domain write the purchasing
        # user can't do by hand — trusted side-effect of cancelling the order.
        with elevate():
            await self._cancel_receipts()
            # Nothing this order was going to bring in is coming now.
            await get_model("SupplyAssignment").cancel_for(Q(supply_purchase_line__order=self.id))
            return await super().action_cancel()

    async def action_reset_draft(self):
        """A cancelled order brought back is supply again on the Replenishment screen."""
        await self._queue_replenishment_refresh()
        return await super().action_reset_draft()

    async def _queue_replenishment_refresh(self):
        """Re-project this order's products on the Replenishment screen — queued, so it runs
        after this commits and not at all if it fails."""
        variants = await get_model("PurchaseOrderLine").filter(order=self.id).values_list(
            "product_variant", flat=True
        ).all()
        await get_model("ReplenishmentNeed").queue_refresh(variants)

    async def _assert_cancellable(self):
        """Goods that arrived make the purchase real, exactly as a bill does.

        `qty_received` is net of goods returned to the vendor, so an order whose every
        delivery went back can still be cancelled.
        """
        await super()._assert_cancellable()
        await self.fetch_related("lines")
        if any(
            line.display_type == "Product" and line.qty_received > 0
            for line in (self.lines or [])
        ):
            raise UserError(
                t(
                    "Goods have already been received on this order, so it cannot be "
                    "cancelled. If the rest will not arrive, use Close Short to finish the "
                    "order with what was received; to undo the delivery, send the goods back "
                    "with Return Items first."
                )
            )

    async def action_mark_done(self):
        """Override to check receipt status before marking done."""
        if self.receipt_status not in ["Fully Received", "Nothing to Receive"] and not self.closed_short:
            raise UserError(
                t(
                    "Goods are still expected on this order. Receive them first — or, if the "
                    "vendor will not deliver the rest, use Close Short."
                )
            )

        return await super().action_mark_done()

    async def action_close_short(self):
        """Finish a partly delivered order with what arrived.

        A vendor that cannot supply the rest leaves an order that is neither cancellable
        (part of it was delivered, and billed) nor completable (the receipts are still
        open). Closing short is the one honest end for it: the outstanding quantities are
        cancelled — the open receipts for them withdrawn — and from then on what arrived is
        all each receivable line commits to, for billing as for completion
        (`PurchaseOrderLineInventory.billable_qty`). The order becomes Done.

        What arrived must be billed first, because a Done order cannot be billed: closing
        an order the vendor is still owed for would strand that bill.
        """
        if self.state != "Purchase Order":
            raise UserError("Only a confirmed purchase order can be closed short.")
        if self.receipt_status == "To Receive":
            raise UserError(
                t(
                    "Nothing has been received on this order yet, so there is nothing to keep. "
                    "Cancel the order instead."
                )
            )
        if self.receipt_status != "Partially Received":
            raise UserError(
                t("Nothing is outstanding on this order. Use Mark as Done once it is fully billed.")
            )

        await self.fetch_related("lines", "lines__product_variant")
        unbilled = []
        short_lines = 0
        for line in self.lines or []:
            if line.display_type != "Product":
                continue
            receivable = await line.is_receivable()
            billable = line.qty_received if receivable else await line.billable_qty()
            if billable - line.qty_billed > 0:
                unbilled.append(
                    line.product_variant.display_name if line.product_variant else line.description
                )
            if receivable and line.qty_received < line.quantity:
                short_lines += 1
        if unbilled:
            raise UserError(
                t(
                    "Bill what was received before closing the order short — still to bill: "
                    "{lines}. Use Create Bill, then close it.",
                    lines=summarize_list(unbilled),
                )
            )

        # Withdrawing the receipts for goods that will not come is the same trusted
        # cross-domain write cancelling the order makes.
        with elevate():
            await self._cancel_outstanding_receipts()
            await self.update(closed_short=True)
            await self.update(state="Done")

        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Order closed short: {count} line was not delivered in full, and its "
                "outstanding quantity is no longer expected.",
                "Order closed short: {count} lines were not delivered in full, and their "
                "outstanding quantities are no longer expected.",
                count=short_lines,
            ),
        }

    async def _cancel_outstanding_receipts(self):
        """Withdraw the open INBOUND receipts of this order — the goods still to arrive.

        Only the inbound legs: in a multi-step reception the inspection and put-away legs
        that follow carry goods already received, which closing short keeps.
        """
        Transfer = get_model("Transfer")
        transfers = (
            await Transfer.filter(
                purchase_order=self.id,
                state__nin=["Done", "Cancelled"],
                transfer_type__direction="Inbound",
            ).all()
        )
        for transfer in transfers:
            await transfer.action_cancel()

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def _receipt_transfer_ids(self):
        """Every transfer this order spawned, in the order the goods travel.

        Seeds come from the purchase_line FK on the move lines, then expand through each
        seed's chain so a multi-step reception reports the inspection and put-away legs
        behind the dock receipt, not the dock receipt alone.

        Reading the chain means reading Transfer, which a purchasing user has no access
        to; this is the same trusted cross-domain read as the rest of the bridge, and the
        legs it returns belong to the order's own warehouse.
        """
        await self.fetch_related("lines", "lines__move_lines")
        return (await _receipt_ids_for_orders([self])).get(self.id, [])

    async def action_view_receipts(self):
        """View related receipt orders — every leg of the chain, not just the dock receipt."""
        transfer_ids = await self._receipt_transfer_ids()

        if not transfer_ids:
            return

        if len(transfer_ids) == 1:
            return await get_action(
                model="Transfer",
                record_id=transfer_ids[0],
            )

        # `transfer_action`, not `receipt_transfer_action`: a chain is mixed-direction (one
        # Inbound dock receipt feeding Internal put-away legs) and get_action ANDs a
        # caller's filter with the action's own, so the Inbound-only Receipts action would
        # strip the internal legs straight back out of the list.
        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={transfer_ids})",
        )

    # =========================================================================
    # RECEIPT INTEGRATION
    # =========================================================================

    async def _receipt_unit_cost(self, line, on_date=None):
        """Net purchase cost of ONE STOCK UNIT of a PO line, in company currency.

        Uses the discounted, pre-tax line subtotal (``subtotal / quantity``) so any
        line discount is reflected, and converts from the PO's currency to the
        company currency (cost layers are stored in company currency) when they
        differ — at ``on_date``, the day the goods are received (inventory is valued at
        the rate of the day it arrives, not the day it was expected). Recoverable taxes
        are excluded by design — a non-recoverable tax would be capitalized via landed
        costs, not here.

        Per stock unit because that is what it multiplies: a receipt records its quantity
        in the product's own unit. A line bought by the dozen at 120 is 10 a unit — paired
        with the per-dozen price, one dozen was valued at 1,440.
        """
        qty = line.quantity
        # Prefer the stored discounted, pre-tax subtotal; if it hasn't been computed
        # yet, derive the net line amount from unit price and discount directly.
        subtotal = line.subtotal
        if subtotal is None:
            subtotal = line.unit_price * qty * (1 - line.discount / 100.0)
        net_unit = (subtotal / qty) if qty else (line.unit_price)

        await self.fetch_related("currency", "company", "company__currency")
        po_currency = self.currency
        company_currency = self.company.currency if self.company else None
        if po_currency and company_currency and po_currency.id != company_currency.id:
            CurrencyRate = get_model("CurrencyRate")
            net_unit = await CurrencyRate.convert(
                net_unit, po_currency.id, company_currency.id,
                self.company.id, on_date or await company_today(self.company_id),
            )

        # Line unit → stock unit: the stock quantity one line unit is.
        await line.fetch_related("uom", "product_variant")
        if line.product_variant and line.uom:
            per_line_unit = await line.product_variant.to_stock_uom(1.0, line.uom)
            if per_line_unit:
                net_unit = net_unit / per_line_unit
        return net_unit

    async def receipt_plan_unit_cost(self, plan, on_date=None):
        """The unit cost a receipt plan of this order capitalizes, priced on ``on_date``.

        The same answer the plan was created with, re-asked on the day the goods arrive so
        a foreign-currency purchase is valued at the rate of that day. A kit's component
        plan takes its share of the kit line's cost.
        """
        await plan.fetch_related("purchase_line", "product_variant")
        line = plan.purchase_line
        if not line:
            return None
        await line.fetch_related("product_variant", "product_variant__product")
        if line.product_variant and plan.product_variant and line.product_variant.id == plan.product_variant.id:
            return await self._receipt_unit_cost(line, on_date)
        # A kit's component: its share was fixed when the plan was made (re-splitting now
        # would weigh components by costs this very receipt is changing). Only the exchange
        # rate moves — re-price the kit line on both days and carry the ratio across.
        planned = await self._receipt_unit_cost(line, self.expected_date)
        if not planned or not plan.unit_cost:
            return None
        return plan.unit_cost * (await self._receipt_unit_cost(line, on_date)) / planned

    async def _kit_component_costs(self, line, components, on_date=None):
        """Allocate a kit PO line's net cost across its flattened components.

        A kit is bought at one price but received as its components, so that price
        must be spread across them for FIFO/Average valuation. Allocate by relative
        value — each component's known unit cost (`get_cost()`) times its received
        quantity — which is the standard way to split a bundle price (mirrors landed
        cost's split-by-value). Fall back to an equal per-unit split when no component
        carries a known cost (nothing better to weight by). Returns
        ``{variant_id: (scaled_qty, unit_cost)}`` in company currency.
        """
        ProductVariant = get_model("ProductVariant")
        # The flattened figures are per ONE kit in the kit product's own unit, so the received
        # quantity has to arrive in that unit before it multiplies them. A line bought by the
        # dozen would otherwise receive a twelfth of the components. The unit cost is per
        # stock unit too, so their product is the line's total.
        await line.fetch_related("uom")
        kit_qty = await line.product_variant.to_stock_uom(line.quantity, line.uom)
        kit_total = await self._receipt_unit_cost(line, on_date) * kit_qty

        rows = []  # (variant_id, scaled_qty, reference_value)
        total_ref = 0.0
        total_qty = 0.0
        for variant_id, qty_per_unit in components.items():
            scaled_qty = kit_qty * qty_per_unit
            variant = await ProductVariant.filter(id=variant_id).prefetch_related("product").first()
            unit_ref = (await variant.get_cost_price() or 0.0) if variant else 0.0
            ref_value = unit_ref * scaled_qty
            rows.append((variant_id, scaled_qty, ref_value))
            total_ref += ref_value
            total_qty += scaled_qty

        result = {}
        for variant_id, scaled_qty, ref_value in rows:
            if scaled_qty <= 0:
                unit_cost = 0.0
            elif total_ref > 0:
                # Value share -> per unit.
                unit_cost = (kit_total * (ref_value / total_ref)) / scaled_qty
            elif total_qty > 0:
                # No value basis: split the total equally per received unit.
                unit_cost = kit_total / total_qty
            else:
                unit_cost = 0.0
            result[variant_id] = (scaled_qty, unit_cost)
        return result

    async def _create_receipts(self):
        """Create receipt orders for confirmed purchase order.

        Uses the operation_type set on the PO to determine the transfer type.
        If no operation_type is set, falls back to finding an Inbound transfer type.

        For kit products, explodes the kit into component transfer plans
        so the receipt contains the individual components, not the kit itself.
        """
        env = env_ctx.get()
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Bom = get_model("Bom")

        await self.fetch_related("lines", "operation_type", "vendor", "company", "currency")
        if self.company:
            await self.company.fetch_related("currency")

        # Resolve transfer type from operation_type or fall back to Inbound
        transfer_type = self.operation_type
        if transfer_type:
            await transfer_type.fetch_related("default_dest_location", "default_source_location", "warehouse")
        else:
            # Fall back: the Inbound transfer type of the company's main warehouse
            warehouse = await get_model("Warehouse").main_for_company(self.company_id)
            if not warehouse:
                return
            transfer_type = (
                await TransferType.filter(
                    direction="Inbound",
                    warehouse=warehouse,
                )
                .prefetch_related("default_dest_location", "warehouse")
                .first()
            )

        if not transfer_type:
            return

        # Collect lines that need receipt (stockable products + kits)
        lines_to_receive = []
        kit_lines = []
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            await line.fetch_related("product_variant", "uom")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            is_kit = product and product.is_kit
            if is_kit:
                kit_lines.append(line)
            elif product and product.track_inventory:
                lines_to_receive.append(line)

        if not lines_to_receive and not kit_lines:
            return

        # Build transfer data
        transfer_data = dict(
            transfer_type=transfer_type.id,
            contact=self.vendor.id if self.vendor else None,
            scheduled_date=self.expected_date or await company_today(self.company_id),
            origin=self.name,
            # The leg the ORDER raises; every following leg inherits it via
            # Transfer.flow_carried_values, so the whole reception names this order.
            purchase_order=self.id,
            company=self.company.id,
        )

        if transfer_type.warehouse:
            transfer_data["warehouse"] = transfer_type.warehouse.id
        if transfer_type.default_dest_location:
            transfer_data["dest_location"] = transfer_type.default_dest_location.id
        if transfer_type.default_source_location:
            transfer_data["source_location"] = transfer_type.default_source_location.id

        # Create transfer
        transfer = await Transfer.create(**transfer_data)

        # Create transfer plans for regular products. Each carries the net purchase
        # unit cost (in company currency) so FIFO/Average valuation capitalizes what
        # was actually paid on receipt (Standard costing ignores it — see CostLayer).
        # The pack the goods were ordered in carries onto the receipt, so the
        # warehouse checks in cartons against a carton-denominated order.
        # Collected and created in ONE call below — a create per line ran every plan's hooks
        # and recomputes once per line.
        plan_vals = []
        for line in lines_to_receive:
            plan_vals.append(dict(
                transfer=transfer.id,
                product_variant=line.product_variant.id,
                quantity=line.quantity,
                uom=line.uom.id if line.uom else None,
                purchase_line=line.id,
                unit_cost=await self._receipt_unit_cost(line, self.expected_date),
                # What the order said about these goods beyond naming them, so the
                # receiving desk checks in against what was ordered.
                description=await TransferPlan.demand_description(
                    line.description, line.product_variant
                ),
                packaging=line.packaging_id,
                packaging_qty=line.packaging_qty,
            ))

        # Explode kit products into component transfer plans (recursive)
        for line in kit_lines:
            product = line.product_variant.product

            bom = await Bom.find_bom(product=product.id, product_variant=line.product_variant)

            if not bom:
                continue

            components = await bom.get_flattened_components(line.product_variant)

            if not components:
                continue

            # Spread the kit line's net cost across its components (relative value),
            # so FIFO/Average value each received component at its share of what was
            # paid for the kit — not 0. Standard-costed components ignore it (valued
            # at their own standard cost in CostLayer).
            allocations = await self._kit_component_costs(line, components, self.expected_date)
            for variant_id, (scaled_qty, unit_cost) in allocations.items():
                plan_vals.append(dict(
                    transfer=transfer.id,
                    product_variant=variant_id,
                    quantity=scaled_qty,
                    purchase_line=line.id,
                    unit_cost=unit_cost,
                    description=await TransferPlan.demand_description(
                        line.description, line.product_variant
                    ),
                ))

        if plan_vals:
            await TransferPlan.create(plan_vals)

        # Confirm the transfer
        await transfer.action_confirm()

    async def _cancel_receipts(self):
        """Cancel related receipt orders."""
        env = env_ctx.get()
        Transfer = get_model("Transfer")

        transfers = await Transfer.filter(
            origin=self.name,
            state__nin=["Done", "Cancelled"],
        ).all()

        for transfer in transfers:
            await transfer.action_cancel()


async def _receipt_ids_for_orders(orders):
    """`{order id: [transfer ids in flow order]}` for a whole page of orders at once.

    Every leg of a reception flow carries a `purchase_order` foreign key: the order sets it
    on the leg it raises, and `Transfer.flow_carried_values` carries it onto each following
    hop and every backorder. So the flow that used to be reconstructed by walking
    `origin_transfer` hop by hop, a query per level per row, is a single indexed lookup for
    the whole page.

    Reading the chain means reading Transfer, which a purchasing user has no access to;
    this is the same trusted cross-domain read as the rest of the bridge, and the legs it
    returns belong to the orders' own warehouses.
    """
    Transfer = get_model("Transfer")

    order_ids = [order.id for order in orders if order.id]
    if not order_ids:
        return {order.id: [] for order in orders}

    with elevate():
        # Reading Transfer is a trusted cross-domain read: a purchasing user has no rights
        # to stock, and the count is a fact about the order rather than a window into it.
        legs = (
            await Transfer.filter(purchase_order__in=order_ids)
            .skip_calculated_fields()
            .order_by("id ASC")
            .all()
        )

    per_order = {order.id: [] for order in orders}
    for leg in legs:
        if leg.purchase_order_id in per_order:
            per_order[leg.purchase_order_id].append(leg)

    # Flow order, not id order — a backorder is raised later than the leg it splits but
    # runs as part of that earlier hop, and callers list the legs in the order goods move.
    # No further queries: the lookup above returned every leg of every flow.
    found = {}
    for order_id, order_legs in per_order.items():
        graph = {leg.id: leg for leg in order_legs}
        ordered = []
        for leg in order_legs:
            if leg.id in ordered:
                continue
            for leg_id in Transfer._ordered_flow_legs(leg.id, graph):
                if leg_id not in ordered:
                    ordered.append(leg_id)
        found[order_id] = ordered
    return found
