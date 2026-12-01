# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from datetime import date, datetime, timedelta


class TransferLinePurchase(Model):
    """Extension of TransferLine to link to purchase order lines."""

    __inherit__ = "TransferLine"

    # === Purchase Order Line Link ===
    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="move_lines",
        description="Purchase Order Line",
        on_delete="SET NULL",
        hint="The purchase order line that created this stock move",
    )

    async def demand_link_vals(self):
        """Report this move's purchase-line link (see TransferLine.demand_link_vals)."""
        vals = await super().demand_link_vals()
        if self.purchase_line_id:
            vals["purchase_line"] = self.purchase_line_id
        return vals

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def create(cls, records):
        """Override create to propagate purchase_line from TransferPlan to TransferLine."""
        result = await super().create(records)

        # Propagate purchase_line from parent TransferPlan if not explicitly set
        for line in result:
            if not line.purchase_line and line.transfer_plan:
                await line.fetch_related("transfer_plan")
                if line.transfer_plan:
                    plan_purchase_line = line.transfer_plan.purchase_line
                    if plan_purchase_line:
                        await line.update(purchase_line=plan_purchase_line.id)

        return result

    async def update(cls, records, **vals):
        """Override update to sync received qty back to purchase order."""
        result = await super().update(records, **vals)

        # If done_qty changed and we have a purchase_line, update purchase order
        if "done_qty" in vals or "state" in vals:
            for record in records:
                if record.purchase_line:
                    await record._sync_received_qty()

        return result

    async def _sync_received_qty(self):
        """Sync received quantity back to the purchase order line."""
        if not self.purchase_line:
            return

        await self.fetch_related("purchase_line", "purchase_line__order")

        env = env_ctx.get()
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        # Force recompute by fetching and saving
        purchase_line = await PurchaseOrderLine.filter(id=self.purchase_line.id).first()
        if purchase_line:
            await purchase_line.compute_qty_received()
            await PurchaseOrderLine.update([purchase_line], qty_received=purchase_line.qty_received)

            # Also update order status
            if purchase_line.order:
                PurchaseOrder = get_model("PurchaseOrder")
                order = await PurchaseOrder.filter(id=purchase_line.order.id).first()
                if order:
                    await order.compute_receipt_status()
                    await PurchaseOrder.update([order], receipt_status=order.receipt_status)

                    # Check if order should be marked as done
                    if (
                        order.receipt_status in ["Fully Received", "Nothing to Receive"]
                        and order.bill_status == "Fully Billed"
                        and order.state == "Purchase Order"
                    ):
                        await PurchaseOrder.update([order], state="Done")


class TransferPlanPurchase(Model):
    """Extension of TransferPlan to link to purchase order lines."""

    __inherit__ = "TransferPlan"

    # === Purchase Order Line Link ===
    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="transfer_plans",
        description="Purchase Order Line",
        on_delete="SET NULL",
        hint="The purchase order line that created this transfer plan",
        # Not carried onto a DUPLICATE (see TransferPlan.origin_model): `qty_received`, the
        # order's receipt count and bill-variance reconciliation all resolve through this
        # FK, so a copy holding it would receive the same order line twice.
        clone=False,
    )

    async def demand_link_vals(self):
        """Carry the purchase line onto a plan derived from this one (backorder, return).

        A receipt backorder that loses this FK stops feeding `qty_received`, the order's
        receipt count, and the bill-variance reconciliation — the order would read as
        never fully received even after the balance arrives.
        """
        vals = await super().demand_link_vals()
        if self.purchase_line_id:
            vals["purchase_line"] = self.purchase_line_id
        return vals


class TransferPurchase(Model):
    """Extension of Transfer to add purchase-related fields and methods."""

    __inherit__ = "Transfer"

    # The order this transfer receives for — set on the leg the order raises, and carried
    # down every following leg by `flow_carried_values` below. A real foreign key rather
    # than a match on the free-text `origin` label: `origin` is written for a human to read
    # and nothing enforces it, so a renamed order or a route that overwrites it would
    # silently change a count.
    #
    # `SET NULL`, never CASCADE: deleting an order must not delete the goods movements it
    # caused.
    purchase_order = ManyToOne(
        "PurchaseOrder",
        related_name="receipt_transfers",
        description="Purchase Order",
        on_delete="SET NULL",
        index=True,
        # A DUPLICATE is a new receipt, not another leg of the original's flow. Cloned
        # it would join the order's count and the order would report a shipment that
        # never belonged to it — the same reason `origin` is not cloned either.
        clone=False,
    )

    def flow_carried_values(self):
        """Carry the order down the chain, so every leg of a multi-step reception names it.

        A two- or three-step reception is a dock receipt, then an inspection, then a
        put-away — separate transfers linked only by `origin_transfer`. All of them are
        this order's reception, and the count has to see them without walking hop by hop.
        """
        vals = super().flow_carried_values()
        if self.purchase_order_id:
            vals["purchase_order"] = self.purchase_order_id
        return vals

    # =========================================================================
    # ON ORDER PROCUREMENT
    # =========================================================================

    async def _dispatch_supply_action(self, step, product, plans, qty_by_plan=None):
        """Handle the 'Buy' action; defer everything else upstream."""
        if step.action == "Buy":
            return await self._procure_buy(product, plans, step, qty_by_plan=qty_by_plan)
        return await super()._dispatch_supply_action(step, product, plans, qty_by_plan=qty_by_plan)

    async def _procure_buy(self, product, plans, route_step, qty_by_plan=None):
        """Create Purchase Order from demand for 'On Demand' products.

        Receives transfer plans (not lines) so procurement works even when
        there's no stock to reserve.

        Vendor selection: best matching ProductVendor entry.
        Pricing: vendor pricelist price first, then product.cost_price fallback.
        """
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVendor = get_model("ProductVendor")

        await product.fetch_related("uom")

        # Aggregate quantities per variant (in product base UoM). Buy only the
        # netted shortfall (see Transfer._supply_demand_qty) — the demand free
        # stock did not already cover — never the full plan qty.
        variant_qtys = {}
        for plan in plans:
            vid = plan.product_variant.id
            variant_qtys[vid] = variant_qtys.get(vid, 0) + await self._supply_demand_qty(
                plan, qty_by_plan
            )

        if not any(q > 0 for q in variant_qtys.values()):
            return

        total_qty = sum(variant_qtys.values())

        # The qualifying price tier, or — when the demand sits below every tier — the
        # cheapest entry point the vendor quotes. Drafting an RFQ for less than a vendor's
        # minimum is a fair thing to ask them, and one they may well accept; COMMITTING to
        # it is not, so the terms are enforced at PurchaseOrder.action_confirm instead of
        # here. Refusing at this point refuses whoever raised the demand — a salesperson
        # confirming a customer order — who can neither renegotiate the vendor line nor
        # decide to buy more.
        vendor_entry = await ProductVendor.get_best_vendor(
            product=product,
            quantity=total_qty,
        ) or await ProductVendor.get_supply_floor(product=product)
        vendor = None
        if vendor_entry:
            await vendor_entry.fetch_related("vendor", "vendor_uom")
            vendor = vendor_entry.vendor

        if not vendor:
            # Says what is being attempted and for what, never what the product is "set to":
            # this runs for demand-driven supply AND for reorder-rule replenishment, and the
            # trigger behind the demand can sit on the product, the sale line, or the rule.
            # Naming a setting the code never read is how a To-Stock component of a kit came
            # to be reported as "set to On Demand".
            source_doc = await self._resolve_source_document()
            if source_doc:
                raise UserError(
                    t(
                        "Product '{product_name}' has to be bought to supply {source}, but it "
                        "has no vendor. Add a vendor in the product's Purchase tab.",
                        product_name=product.name,
                        source=source_doc,
                    )
                )
            raise UserError(
                t(
                    "Product '{product_name}' has to be bought to cover this demand, but it "
                    "has no vendor. Add a vendor in the product's Purchase tab.",
                    product_name=product.name,
                )
            )

        # Determine line UoM: vendor_uom or product base UoM
        line_uom = None
        if vendor_entry and vendor_entry.vendor_uom:
            line_uom = vendor_entry.vendor_uom
        elif product.uom:
            line_uom = product.uom

        await self.fetch_related("company", "transfer_type")

        # Find the Inbound transfer type for the warehouse
        TransferType = get_model("TransferType")
        receipt_op_type = None
        if self.warehouse:
            receipt_op_type = await TransferType.filter(
                direction="Inbound",
                warehouse=self.warehouse,
            ).first()
        if not receipt_op_type:
            receipt_op_type = await TransferType.filter(
                direction="Inbound",
            ).first()

        # The PO's Source is the true originating document (the sales
        # order / MO / replenishment reason this supply serves) — resolved from
        # this transfer's origin, walking the chain if a supply leg arrived
        # without one. Never the transfer's own `WH-OUT/…` name, which is
        # meaningless on a PO; if there's no real source, leave it blank (the
        # SO↔PO link is carried by FKs/pegging, not this string).
        source_doc = await self._resolve_source_document()

        # Extension hooks: bridge modules narrow reuse scope and add fields
        # to the new PO (e.g. sale_purchase scopes by sale_order so on-order
        # POs stay 1:1 with the SO, and SO-linked POs don't mix with
        # stock-replenishment POs).
        extra_reuse_filter = await self._procure_buy_po_reuse_filter(plans)
        extra_create_vals = await self._procure_buy_po_create_vals(plans)

        # Reuse an existing draft PO for the same vendor/company/operation type
        po = await PurchaseOrder.filter(
            vendor=vendor,
            company=self.company,
            operation_type=receipt_op_type,
            state="RFQ",
            **extra_reuse_filter,
        ).first()

        if po:
            # Append origin for traceability
            if source_doc and source_doc not in (po.origin or ""):
                new_origin = f"{po.origin}, {source_doc}" if po.origin else source_doc
                await po.update(origin=new_origin)
        else:
            po = await PurchaseOrder.create(
                vendor=vendor,
                operation_type=receipt_op_type,
                company=self.company,
                origin=source_doc,
                **extra_create_vals,
            )

        # Load existing PO lines so we can merge quantities for the same variant
        existing_lines = await PurchaseOrderLine.filter(
            order=po,
            display_type="Product",
        ).all()
        existing_by_variant = {line.product_variant.id: line for line in existing_lines if line.product_variant}

        for plan in plans:
            vid = plan.product_variant.id
            if vid in variant_qtys and variant_qtys[vid] > 0:
                qty = variant_qtys.pop(vid)

                # Convert qty from product base UoM to vendor UoM if different
                if line_uom and product.uom and line_uom.id != product.uom.id:
                    qty = await product.uom.convert(qty, line_uom)

                # Get price from vendor pricelist or fall back to cost_price
                unit_price = product.cost_price
                if vendor_entry:
                    unit_price = vendor_entry.price or unit_price

                # Merge into existing line or create new one
                if vid in existing_by_variant:
                    existing_line = existing_by_variant[vid]
                    await existing_line.update(
                        quantity=existing_line.quantity + qty,
                    )
                else:
                    # The vendor is told which of OUR products this is, in the words a buyer
                    # typing the line would get — the SKU, the variant, our purchase
                    # description or the vendor's own name for the goods. It used to be a
                    # bare `product.name`, so a procured line read nothing like the same
                    # line entered by hand.
                    #
                    # The demand's instruction is APPENDED, never substituted: a "To Order"
                    # sale line bought in to fill it carries a spec the vendor has to build
                    # to, but that spec does not say which product it is — and the sale
                    # line's own text is written for the customer, so handing it over whole
                    # would put the SALES description on a purchase order and drop the
                    # purchase one.
                    description = await PurchaseOrderLine.compose_description(
                        plan.product_variant, vendor_entry
                    )
                    instruction = (plan.description or "").strip()
                    if instruction:
                        description = f"{description}\n{instruction}"
                    # A blanket agreement with this vendor prices the line and is drawn down
                    # by it — replenishment is the bulk of what an agreement exists to cover.
                    # If the demand outruns what is left, auto-confirm leaves the RFQ for a
                    # buyer rather than refusing the sale that raised it.
                    terms = await PurchaseOrderLine.agreement_terms(
                        po, plan.product_variant, uom=line_uom
                    )
                    await PurchaseOrderLine.create(
                        order=po,
                        display_type="Product",
                        product_variant=plan.product_variant,
                        description=description,
                        quantity=qty,
                        unit_price=terms["unit_price"] if terms else unit_price,
                        uom=line_uom,
                        agreement_line=terms["agreement_line"] if terms else None,
                    )

        await self._apply_vendor_lead_time(po, vendor_entry)

        if route_step.auto_confirm:
            # Leaves the RFQ standing rather than raising when the vendor's terms outrun the
            # demand: this runs inside the sale confirmation that caused the demand.
            await po.auto_confirm_from_procurement()
        return po

    async def _apply_vendor_lead_time(self, po, vendor_entry):
        """Date the procured PO by the vendor's own lead time.

        Procurement runs headlessly — no form, so no ui_effect — and a PO that reaches
        a buyer with a blank Expected Date tells the warehouse nothing and leaves the
        receipt it generates dated today. The vendor entry chosen for pricing is the
        one that governs delivery too, so its lead time is what applies here.

        Pushes out only, for the same reason the form does: several rounds of demand
        merge into one draft PO, and one receipt cannot arrive before its slowest line.

        A vendor with no lead time on file falls back to the demand's own date — the
        reorder rule's lead time, or the delivery date the goods are being bought for.
        It is the only statement available of when this is due, and it beats dating
        the receipt today and calling a six-week order immediately overdue.
        """
        Configuration = get_model("Configuration")

        buffer_days = await Configuration.get_config(
            "purchase_receipt_buffer_days", po.company_id
        )
        lead = vendor_entry.lead_time if vendor_entry else 0
        if not lead and self.scheduled_date:
            demand = self.scheduled_date
            if isinstance(demand, str):
                demand = datetime.fromisoformat(demand)
            demand_date = demand.date() if isinstance(demand, datetime) else demand
            # Measured in the frame the demand is STORED in. `scheduled_date` is naive UTC
            # (the replenishment rule builds it as `utc_now() + lead_days`), and
            # `date.today()` is the server's LOCAL date — so subtracting one from the other
            # is wrong by a day for every hour the two calendars disagree. East of UTC that
            # is local midnight until the offset, and it dated every procured order a day
            # early there while looking perfect on a UTC machine.
            lead = max(0, (demand_date - utc_now().date()).days)
        expected = date.today() + timedelta(days=lead + (buffer_days or 0))

        if po.expected_date is None or po.expected_date < expected:
            await po.update(expected_date=expected)

    async def _procure_buy_po_reuse_filter(self, plans):
        """Extension hook: extra filter kwargs for the `_procure_buy` PO reuse query.

        Bridge modules override this to narrow the reuse scope (e.g.
        sale_purchase scopes by sale_order so SO-linked POs don't merge
        with stock-replenishment POs).
        """
        return {}

    async def _procure_buy_po_create_vals(self, plans):
        """Extension hook: extra field values for the `_procure_buy` new-PO create.

        Bridge modules override this to inject links like `sale_order` when
        creating a fresh PO from SO-triggered procurement.
        """
        return {}

    # =========================================================================
    # HELPER METHODS
    # =========================================================================

    async def _acquisition_unit_cost(self, line):
        """A purchase receipt capitalizes what was paid, at the rate of the day it ARRIVES.

        The plan's cost was priced when the order was confirmed, at its expected date; a
        foreign-currency purchase received later is a non-monetary asset valued at the
        receipt-date rate, which is also the rate the vendor-bill variance measures from.
        """
        await self.fetch_related("transfer_type")
        plan = line.transfer_plan
        if (
            plan
            and not self.is_return
            and self.transfer_type
            and self.transfer_type.move_type == "Receipt"
        ):
            # Reading the order is the same trusted cross-domain read as the rest of receipt
            # validation.
            unit_cost = None
            with elevate():
                await plan.fetch_related("purchase_line", "purchase_line__order")
                if plan.purchase_line and plan.purchase_line.order:
                    arrived = self.effective_date.date() if self.effective_date else date.today()
                    unit_cost = await plan.purchase_line.order.receipt_plan_unit_cost(plan, arrived)
            if unit_cost:
                return unit_cost
        return await super()._acquisition_unit_cost(line)

    async def get_purchase_order(self):
        """Get the linked purchase order via the transfer lines' purchase_line FK."""
        await self.fetch_related("lines", "lines__purchase_line")
        for line in self.lines or []:
            if line.purchase_line:
                await line.purchase_line.fetch_related("order")
                if line.purchase_line.order:
                    return line.purchase_line.order
        return None

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_validate(self):
        """Override to trigger MTO delivery reservation after receipt validation."""
        # Validating a receipt writes back received qty onto the PurchaseOrder lines and
        # reserves linked sale deliveries — cross-domain writes the receiving inventory user
        # has no access to. Trusted cascade of the receipt validation; elevate the override.
        with elevate():
            result = await super().action_validate()
            if self.state == "Done":
                await self._resync_purchase_lines_received()
            await self._trigger_mto_delivery_reservation()
        return result

    async def _resync_purchase_lines_received(self):
        """Refresh received qty on linked purchase lines after the transfer is Done.

        The per-line done_qty sync runs before the Done transition, so the signed
        compute_qty_received must be re-run here — this is what makes a real
        receipt raise received, and a validated *vendor return* net it back down.
        """
        await self.fetch_related("lines", "lines__purchase_line")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        seen = set()
        for line in self.lines or []:
            pol = line.purchase_line
            if not pol or pol.id in seen:
                continue
            seen.add(pol.id)
            fresh = await PurchaseOrderLine.filter(id=pol.id).first()
            if not fresh:
                continue
            await fresh.compute_qty_received()
            await PurchaseOrderLine.update([fresh], qty_received=fresh.qty_received)

    async def action_create_return(self):
        """Inventory door: on a PO-linked receipt, hand off to the *purchase* return flow.

        Returning goods received against a purchase order is a vendor return, not a bare
        reverse transfer: it nets the purchase line's received quantity and issues a debit
        note, and it's owned by the *order*, not this picking. So rather than silently
        minting a PurchaseReturn + debit note from an inventory screen (magic the warehouse
        user can't see and, for an inventory-only user, has no access to), this button just
        *routes* to the order's own return door for a user who can run it, and tells an
        inventory-only user where the return actually lives. Nothing is created here.
        Non-purchase transfers fall through to the generic reverse-transfer behavior.
        """
        await self.fetch_related("transfer_type")
        direction = self.transfer_type.direction if self.transfer_type else None
        if direction == "Inbound":
            order = await self.get_purchase_order()
            if order:
                if not self._user_can_return_purchase():
                    raise UserError(
                        t(
                            "Return these from purchase order {order} — a vendor return is "
                            "registered there, by a purchasing user.",
                            order=order.name,
                        )
                    )
                return await order.action_return_items()
        return await super().action_create_return()

    def _user_can_return_purchase(self):
        """Whether the current user may run the vendor return flow (create a PurchaseReturn).

        Keys on the same model-access the flow ultimately needs (PurchaseReturn create),
        read from the cached user registry — so an inventory-only user (no Purchase access)
        is refused here instead of hitting a raw permission error deeper in the flow.
        """
        env = env_ctx.get()
        user_data = env.user_data if env else {}
        if "core_admin" in user_data.get("group_names", []):
            return True
        return any(
            ma.get("model") == "PurchaseReturn" and ma.get("create")
            for ma in user_data.get("model_access", [])
        )

    async def _trigger_mto_delivery_reservation(self):
        """After validating a receipt, reserve any deliveries waiting on this stock.

        The receipt -> PO link is resolved via the purchase_line FK
        (get_purchase_order). The PO -> sale order -> delivery link lives in the
        sale_purchase bridge, so the actual reservation is delegated to
        _reserve_procured_deliveries(), which that bridge overrides. Base is a
        no-op because purchase_inventory can't see sales.
        """
        # Every leg of the reception, not only the dock receipt. In a two- or three-step
        # reception the Receipt lands the goods at Input, where nothing that waits on them
        # can reserve; it is the put-away (an Internal leg) that brings them to Stock. Firing
        # on the Receipt alone released the waiting delivery while its goods were still a
        # step away, and nothing ever released it again. Each leg names the order through
        # `purchase_order`, carried down the chain (`flow_carried_values`); releasing on an
        # intermediate leg is harmless — what has not arrived is simply not reserved yet.
        await self.fetch_related("transfer_type")
        if not self.transfer_type or self.transfer_type.move_type not in ("Receipt", "Internal"):
            return
        if self.state != "Done" or self.is_return:
            return

        await self.fetch_related("purchase_order")
        po = self.purchase_order or await self.get_purchase_order()
        if not po:
            return

        await self._reserve_procured_deliveries(po)

    async def _reserve_procured_deliveries(self, purchase_order):
        """Hook: reserve deliveries waiting on stock procured by this PO.

        No-op here; overridden by the sale_purchase bridge, which can walk
        PurchaseOrder.sale_order -> deliveries via FKs.
        """
        return

    async def action_view_purchase_order(self):
        """View the linked purchase order."""
        order = await self.get_purchase_order()
        if not order:
            raise UserError("No purchase order linked to this transfer.")

        return await get_action(
            model="PurchaseOrder",
            global_filter=f"Q(id__eq={order.id})",
        )
