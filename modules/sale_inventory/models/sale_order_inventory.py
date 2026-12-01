# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from datetime import date, timedelta


class SaleOrderInventory(Model):
    """Extension of SaleOrder to add inventory/delivery integration."""

    __inherit__ = "SaleOrder"

    # The delivery address stays editable only while goods are still to leave. With stock
    # tracked, "still open" is the delivery status, not the order state: a confirmed order
    # whose goods have all shipped has nothing left for the address to route, and changing
    # it would leave the order naming somewhere the goods never went. Same id as the sales
    # rule, so this replaces it rather than adding a second one.
    _controlled_edits = [
        {
            "rows": False,
            "id": "sale_delivery_address_open",
            "exclusions": ["delivery_address"],
            "condition": "Q(state='Confirmed') & Q(delivery_status__in=['To Deliver', 'Partially Delivered'])",
        },
    ]

    # === Delivery ===
    warehouse = ManyToOne(
        "Warehouse",
        related_name="sale_orders",
        description="Warehouse",
        on_delete="RESTRICT",
        # Not required at the schema level: a quote can legitimately exist before a
        # warehouse is resolvable (e.g. during a multi-app install where the sales
        # demo loads before inventory has created a default warehouse). It is
        # resolved by `default` when one exists, and enforced at delivery time —
        # action_confirm raises if a to-deliver order still has no warehouse. A
        # NOT NULL column here contradicts that "only required once there's
        # something to deliver" rule and blocks warehouse-less drafts.
        default=lambda self: self.get_default_warehouse(),
    )

    # === Promised Delivery ===
    # Redeclared (it replaces the base field): with stock, the promise follows what the
    # lines take to deliver — `compute_commitment_date` — on every path, not only the form.
    commitment_date = Date(
        description="Commitment Date",
        hint="Promised delivery date to customer",
        required=True,
        calculate="compute_commitment_date",
        store=True,
        readonly=False,
    )

    # === Delivery Status (Computed) ===
    delivery_status = Selection(
        choices=["Nothing to Deliver", "To Deliver", "Partially Delivered", "Fully Delivered"],
        description="Delivery Status",
        calculate="compute_delivery_status",
        track=True,
        store=True,
        clone=False,
    )

    # === Related Documents (Computed) ===
    deliveries_count = Integer(
        description="Deliveries Count",
        calculate="compute_deliveries_count",
        store=False,
    )

    async def get_default_warehouse(self):
        """Get the default warehouse for this order's company.

        The order's OWN company wins whenever it is known — set on an existing record, or
        provided in the create vals of a new one (create() applies vals before defaults
        run, so `company_id` is already populated here). So an order raised FOR another
        company — a job looping companies, an import, a user acting in a second company —
        defaults to THAT company's warehouse, never the creating user's, which would cross
        companies and be refused by the same-company reference check. Only a truly
        company-less new order falls back to the user's company.

        Which of that company's warehouses is `Warehouse.main_for_company` — the one answer
        every default shares. A hand-written `order_by("sequence")` here left a tie to the
        database: two warehouses at the same sequence and an order shipped from a depot with
        no stock while the stock sat in the main warehouse.
        """
        Warehouse = get_model("Warehouse")
        company = None
        if self.company_id:
            await self.fetch_related("company")
            company = self.company
        if not company:
            company = await get_user_company(self)
        if company:
            return await Warehouse.main_for_company(company.id)
        return None

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("lines", "lines__qty_delivered", "lines__quantity", "state")
    async def compute_delivery_status(self):
        """Compute delivery status based on lines."""
        for record in self:
            if record.state not in ["Confirmed", "Done"]:
                record.delivery_status = "Nothing to Deliver"
                continue


            total_qty = 0.0
            total_delivered = 0.0
            has_deliverable = False

            for line in record.lines or []:
                if line.display_type != "Product":
                    continue
                # Check if product requires delivery (stockable or kit)
                if line.product_variant:
                    await line.fetch_related("product_variant")
                    await line.product_variant.fetch_related("product")
                    product = line.product_variant.product
                    is_kit = product and product.is_kit
                    if product and (product.track_inventory or is_kit):
                        has_deliverable = True
                        total_qty += line.quantity
                        total_delivered += line.qty_delivered

            if not has_deliverable:
                record.delivery_status = "Nothing to Deliver"
            elif total_delivered <= 0:
                record.delivery_status = "To Deliver"
            elif total_delivered < total_qty:
                record.delivery_status = "Partially Delivered"
            else:
                record.delivery_status = "Fully Delivered"

    @Model.calculate("lines", "lines__transfer_plans")
    async def compute_deliveries_count(self):
        """Count related delivery orders — the whole chain, not just its last leg.

        Derived from the precise demand FK (TransferPlan.sale_line), not by
        matching the free-text `origin` string against the order name. Plans
        are counted rather than reservation lines because a delivery for
        out-of-stock demand legitimately has no reservation lines yet — it is
        still a real, pending delivery order and must be counted. `origin`
        remains a human-readable label.

        A multi-step delivery carries that FK on the shipment leg alone (see
        `Transfer.chain_transfer_ids` for why it must), so the raw FK set counts 1
        for a pick → pack → ship flow. Expanding through the chain reports all
        three — the transfers the order actually spawned.
        """
        by_order = await _delivery_ids_for_orders([record for record in self if record.id])
        for record in self:
            # New records have no deliveries
            record.deliveries_count = len(by_order.get(record.id, ())) if record.id else 0

    # =========================================================================
    # LEAD TIMES
    # =========================================================================

    async def _earliest_delivery_date(self):
        """The soonest this order's whole contents can be delivered.

        The order ships as one promise, so the longest line wins — a two-day item on
        the same order as a ten-day one is still a ten-day order. The company's
        Delivery Buffer is added on top so a business can promise itself some slack
        without padding every product.
        """
        Configuration = get_model("Configuration")
        ProductVariant = get_model("ProductVariant")

        await self.fetch_related("lines")
        # Read the lead times in ONE query off the lines' FK ids rather than resolving
        # each line's relation. This runs from a ui_effect against an unsaved order whose
        # lines are in-memory references the form posted, so a per-line relation fetch is
        # both N queries and fragile — an id that doesn't resolve leaves the relation
        # unfetched and detonates on the next read. Ids that no longer exist simply
        # contribute no lead time.
        variant_ids = {line.product_variant_id for line in (self.lines or []) if line.product_variant_id}
        lead = 0
        if variant_ids:
            # Read the EFFECTIVE lead time (the variant's own, else the product's), never the
            # raw column: a blank variant means "inherit", and reading the column treated it
            # as a deliberate zero — so a product whose variants were never opened promised
            # same-day delivery. `product` is prefetched so resolving the override costs no
            # extra query per variant.
            variants = await (
                ProductVariant.filter(id__in=list(variant_ids)).prefetch_related("product").all()
            )
            await RecordList(variants).hydrate_calculated_fields(
                only_fields={"effective_customer_lead_time"}
            )
            lead = max((v.effective_customer_lead_time for v in variants), default=0)

        buffer_days = await Configuration.get_config(
            "sales_delivery_buffer_days", self.company_id
        )
        return date.today() + timedelta(days=lead + (buffer_days or 0))

    @Model.calculate("lines", "lines__product_variant", "company", "state")
    async def compute_commitment_date(self):
        """Push the Commitment Date out to the earliest date the lines actually allow.

        Only ever pushes OUT, never pulls in: a date already promised further out is a
        deliberate promise (or a customer's own requested date) and must not be quietly
        walked back when a line is edited. Removing the long-lead line therefore leaves
        the date where it was — the salesperson shortens it themselves, which is the
        right way round for a number the customer has been told. An order raised through
        the API, an import or the shop gets the same honest date a typed one does.
        """
        for record in self:
            if record.state in ("Confirmed", "Done", "Cancelled"):
                # A confirmed order's date is the promise made at confirmation
                # (`_settle_commitment_date`) and is frozen with the order; a line added
                # afterwards raises its own delivery rather than moving the promise. (An order
                # created already confirmed — an import of history — still gets one.)
                record.commitment_date = (
                    record.commitment_date or await record._earliest_delivery_date()
                )
                continue
            earliest = await record._earliest_delivery_date()
            current = record.commitment_date
            if isinstance(current, str):
                current = date.fromisoformat(current[:10])
            record.commitment_date = earliest if current is None or current < earliest else current

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def update(cls, records, **vals):
        """Follow a re-routed delivery address onto the pickings that haven't gone yet.

        The address on a picking is where the goods are actually taken, so changing it
        on the order has to reach the warehouse or the change is cosmetic — the order
        says one thing and the delivery note another. Everything still to leave is
        updated, including a picking mid-pick: where a shipment is going can change
        right up until it goes, unlike its contents. A Done picking is a record of what
        already shipped and a Cancelled one is inert, so both keep the address they had.
        """
        result = await super().update(records, **vals)

        if "delivery_address" not in vals:
            return result

        Transfer = get_model("Transfer")
        for record in records:
            await record.fetch_related("delivery_address", "contact")
            contact = record.delivery_address or record.contact
            if not contact:
                continue
            # Same trusted cross-domain write as the rest of the bridge: authorization is
            # the order edit, which the endpoint already proved.
            with elevate():
                transfer_ids = await record._delivery_transfer_ids()
                if not transfer_ids:
                    continue
                pending = await Transfer.filter(
                    id__in=transfer_ids, state__nin=["Done", "Cancelled"]
                ).all()
                if pending:
                    await Transfer.update(pending, contact=contact.id)
                await record._note_address_change_spared_shipped(transfer_ids)

        return result

    async def _note_address_change_spared_shipped(self, transfer_ids):
        """Say on the order which shipments took the new address and which kept the old one.

        Only when some have already shipped: that is the case where the order and its
        delivery notes now disagree on purpose, and the tracked field change alone reads as
        if everything was re-routed. Every pending leg was updated (picks and packs too); the
        note names the outbound shipments, which is what a person thinks of as a delivery.
        """
        Transfer = get_model("Transfer")
        outbound = Transfer.filter(id__in=transfer_ids, transfer_type__direction="Outbound")
        shipped = await outbound.filter(state="Done").order_by("id ASC").all()
        if not shipped:
            return
        pending = await outbound.filter(state__nin=["Done", "Cancelled"]).order_by("id ASC").all()

        sentences = []
        if pending:
            sentences.append(t_plural(
                "The new address was applied to {count} pending delivery: {names}.",
                "The new address was applied to {count} pending deliveries: {names}.",
                count=len(pending), names=summarize_list([p.name for p in pending]),
            ))
        sentences.append(t_plural(
            "{count} delivery already shipped keeps the address it went to: {names}.",
            "{count} deliveries already shipped keep the address they went to: {names}.",
            count=len(shipped), names=summarize_list([s.name for s in shipped]),
        ))

        author = None
        user = await get_current_user(self)
        if user:
            await user.fetch_related("contact")
            author = user.contact
        await get_model("Message").create_message(
            body=" ".join(sentences),
            subject=t("Delivery address changed"),
            author=author,
            message_type="Note",
            model="SaleOrder",
            document=self.id,
            contacts=[],
            attachments=[],
        )

    async def action_confirm(self):
        """Override to create deliveries after confirmation."""
        # Confirming a sale is one trusted business operation whose cascade reaches across into
        # inventory — creating the delivery Transfer/plans AND recomputing delivery status —
        # all on models the salesperson has no access to. Authorization is the confirm itself
        # (the caller already proved order access at the endpoint), so run the whole cascade
        # elevated rather than whack-a-mole around each inventory touch.
        with elevate():
            await self._settle_commitment_date()
            result = await super().action_confirm()
            await self._create_deliveries()

        return result

    async def _settle_commitment_date(self):
        """Give an unpromised order an honest delivery date before it is confirmed.

        The date was pushed out to what the lines allow when they were set
        (`compute_commitment_date`), but days may have passed since: a quote promising
        today, confirmed a week later, would promise the customer stock that takes a
        fortnight to source. A date of today or earlier at confirmation was never a promise
        anyone made, so it is safe to replace with the real earliest date. A future date was
        chosen deliberately and is left exactly as it is.
        """
        if self.commitment_date is None or self.commitment_date <= date.today():
            earliest = await self._earliest_delivery_date()
            if self.commitment_date is None or earliest > self.commitment_date:
                await self.update(commitment_date=earliest)

    async def action_cancel(self):
        """Override to cancel deliveries when order is cancelled."""
        # Same trusted-operation boundary as action_confirm: the cancel checks invoices and
        # tears down the linked delivery Transfers — cross-domain reads/writes the salesperson
        # can't do. Elevate the whole override.
        with elevate():
            # Refuse early (before tearing down deliveries) if the order is invoiced.
            await self._check_cancellable()
            # Cancel related deliveries first
            await self._cancel_deliveries()
            # Call parent action_cancel
            return await super().action_cancel()

    async def action_mark_done(self):
        """Override to check delivery status before marking done."""
        if self.delivery_status not in ["Fully Delivered", "Nothing to Deliver"]:
            raise UserError("Order has pending deliveries.")

        # Call parent action_mark_done
        return await super().action_mark_done()

    async def reserve_pending_deliveries(self):
        """Reserve this order's pending delivery transfers against just-arrived stock.

        The shared make-to-order release primitive: when supply the order was
        waiting on completes — a procured receipt is validated (Buy) or a
        manufacturing order is produced (Manufacture) — the delivery that could
        not reserve stock at confirm time now can. Both supply bridges resolve
        their supply document back to this SaleOrder and call this method, so the
        release behaves identically regardless of how the goods were procured.

        Deliveries are resolved by the PLAN-level FK (SaleOrderLine.transfer_plans
        -> TransferPlan.transfer), not the line-level one. A transfer plan exists for
        every delivery line — including a fully-waiting delivery that reserved no
        stock, which has NO TransferLines yet (explode fabricates none when nothing
        is available). Resolving via lines would miss exactly the deliveries this
        release must reserve. Partial-delivery backorders are included too (their
        plans carry the same sale_line). Only Waiting/Ready delivery transfers are
        (re-)reserved; a per-delivery failure is logged, never raised, so it cannot
        block the supply document's own validation.
        """
        await self.fetch_related("lines", "lines__transfer_plans")
        delivery_ids = set()
        for line in self.lines or []:
            for plan in line.transfer_plans or []:
                if plan.transfer_id:
                    delivery_ids.add(plan.transfer_id)

        Transfer = get_model("Transfer")
        # The legs that draw on stock, too. In a multi-step delivery the leg that has to
        # reserve from Stock is the PICK — an Internal transfer whose plans carry no sale
        # line by design — while the ship leg sources from Output and waits its turn. Every
        # leg names the order (`sale_order`, carried down the chain), so they are found by
        # it; a follower still queued behind its predecessor (`chain_state` Pending) has
        # nothing at its source yet and is released by that predecessor instead.
        delivery_ids.update(
            await Transfer.filter(sale_order=self.id, state__in=["Waiting", "Ready"])
            .values_list("id", flat=True)
            .all()
        )
        if not delivery_ids:
            return

        deliveries = await (
            Transfer.filter(id__in=list(delivery_ids), state__in=["Waiting", "Ready"])
            .prefetch_related("transfer_type")
            .all()
        )
        for delivery in deliveries:
            await delivery.fetch_related("transfer_type")
            if not delivery.transfer_type or delivery.transfer_type.move_type not in ("Delivery", "Internal"):
                continue
            if delivery.is_return or delivery.chain_state == "Pending":
                continue
            try:
                # Sweep, not a user click: nothing reads the outcome here, and a delivery
                # whose stock has not arrived yet is the normal case (genuine failures
                # still land in the handler below).
                # `supply_arrived`: this runs because the supply raised for these lines has
                # just been received or produced. It is what lets a dedicated ("To Order")
                # plan be reserved at all — every other caller declines to serve one from
                # free stock, which is correct for them and left this promise ("will be
                # reserved automatically once the supply arrives") unimplemented.
                #
                # Under a savepoint: reserving works plan by plan, writing reservations and
                # rebuilding lines as it goes, so a failure on a later plan (or in the
                # availability check) left the earlier plans' half-made reservation to commit
                # with the supply document's validation. Rolled back, the delivery is exactly
                # as it was — still Waiting, and reserved by the next arrival or a user.
                async with savepoint():
                    await delivery.reserve_available_stock(supply_arrived=True)
                    await delivery._check_availability()
                    await delivery.save()
            except Exception:
                logger.exception(
                    "MTO delivery reservation failed for delivery %s (sale order %s)",
                    delivery.name,
                    self.name,
                )

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def _delivery_transfer_ids(self):
        """Every transfer this order spawned, in the order the goods travel.

        Resolves the seed legs via `transfer_plans` — not `move_lines`: a delivery for
        out-of-stock demand has a plan but no reservation/move lines yet, so matching on
        `move_lines` would miss a real pending delivery. Then expands each seed through
        its chain, so a multi-step delivery reports the picks and packs feeding the
        shipment rather than the shipment alone.

        Reading the chain means reading Transfer, which a salesperson has no access to;
        this is the same trusted cross-domain read as the rest of the bridge, and the
        legs it returns belong to the order's own warehouse, so it stays within the
        order's company — the count is a fact about the order, not a window into stock.
        """
        await self.fetch_related("lines", "lines__transfer_plans")
        return (await _delivery_ids_for_orders([self])).get(self.id, [])

    async def action_view_deliveries(self):
        """View related delivery orders — every leg of the chain, not just the shipment."""
        transfer_ids = await self._delivery_transfer_ids()

        if not transfer_ids:
            return

        if len(transfer_ids) == 1:
            return await get_action(
                model="Transfer",
                record_id=transfer_ids[0],
            )

        # `transfer_action`, not `delivery_transfer_action`: a chain is mixed-direction
        # (Internal picks and packs feeding one Outbound shipment) and get_action ANDs a
        # caller's filter with the action's own, so the Outbound-only Deliveries action
        # would strip the internal legs straight back out of the list.
        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={transfer_ids})",
        )

    # =========================================================================
    # DELIVERY INTEGRATION
    # =========================================================================

    async def _delivery_excluded_line_ids(self):
        """Sale-order line ids to exclude from warehouse delivery.

        Empty by default. Bridges override it instead of reimplementing
        `_create_deliveries` — e.g. `sale_purchase` excludes dropshipped lines, which
        the vendor ships directly.
        """
        return set()

    async def _create_deliveries(self):
        """Create delivery orders for confirmed order.

        For kit products, explodes the kit into component transfer plans
        so the delivery contains the individual components, not the kit itself.
        Lines returned by `_delivery_excluded_line_ids` (e.g. dropshipped) are skipped.
        """
        env = env_ctx.get()
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Bom = get_model("Bom")

        await self.fetch_related("lines", "warehouse", "delivery_address", "contact", "company")

        excluded_line_ids = await self._delivery_excluded_line_ids()

        # Collect lines that need delivery (stockable products + kits), skipping any
        # excluded (e.g. dropshipped) lines.
        lines_to_deliver = []
        kit_lines = []
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            if line.id in excluded_line_ids:
                continue
            await line.fetch_related("product_variant", "uom")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            is_kit = product and product.is_kit
            if is_kit:
                kit_lines.append(line)
            elif product and product.track_inventory:
                lines_to_deliver.append(line)

        # Mark stock-fulfilled lines so their delivered quantity is owned by
        # inventory transfers — the shared base discriminator drives the
        # qty_delivered readonly rule and write-guard (qty_delivered itself is
        # still pushed from transfers via compute_qty_delivered / delivery_sync).
        stock_lines = [l for l in (lines_to_deliver + kit_lines) if l.delivery_source != "Stock"]
        if stock_lines:
            SaleOrderLine = get_model("SaleOrderLine")
            await SaleOrderLine.update(stock_lines, delivery_source="Stock")

        if not lines_to_deliver and not kit_lines:
            return  # Nothing to deliver (e.g. all dropshipped) — no warehouse required

        # A warehouse is only required once we know there's something to deliver.
        if not self.warehouse:
            raise UserError("Please set a warehouse on the sales order before confirming.")

        # Get outbound transfer type
        transfer_type = (
            await TransferType.filter(
                direction="Outbound",
                warehouse=self.warehouse,
            )
            .prefetch_related("default_source_location")
            .first()
        )

        if not transfer_type:
            return  # No transfer type configured

        # Create transfer
        delivery_contact = self.delivery_address or self.contact
        transfer = await Transfer.create(
            transfer_type=transfer_type.id,
            warehouse=self.warehouse.id,
            source_location=transfer_type.default_source_location.id if transfer_type.default_source_location else None,
            contact=delivery_contact.id if delivery_contact else None,
            scheduled_date=self.commitment_date or date.today(),
            origin=self.name,
            # The leg the ORDER raises. Every following leg inherits it via
            # Transfer.flow_carried_values, so the whole flow names this order.
            sale_order=self.id,
            company=self.company.id,
        )

        # Create transfer plans for regular products. The pack the customer ordered in
        # carries onto the picking, so the warehouse picks and packs in the same unit
        # the order was placed in.
        for line in lines_to_deliver:
            await line.fetch_related("route")
            wording = await TransferPlan.demand_description(line.description, line.product_variant)
            await TransferPlan.create(
                transfer=transfer.id,
                product_variant=line.product_variant.id,
                quantity=line.quantity,
                uom=line.uom.id if line.uom else None,
                sale_line=line.id,
                route=line.route.id if line.route else None,
                # What the customer's line SAYS beyond naming the product — a picker
                # reading "ENGRAVED: Happy Birthday Bob" takes a different unit off the
                # shelf than one reading only the product name.
                description=wording,
                packaging=line.packaging_id,
                packaging_qty=line.packaging_qty,
            )

        # Explode kit products into component transfer plans (recursive)
        for line in kit_lines:
            product = line.product_variant.product
            wording = await TransferPlan.demand_description(line.description, line.product_variant)

            bom = await Bom.find_bom(product=product.id, product_variant=line.product_variant)

            if not bom:
                continue

            components = await bom.get_flattened_components()

            if not components:
                continue

            for variant_id, qty_per_unit in components.items():
                scaled_qty = line.quantity * qty_per_unit
                await TransferPlan.create(
                    transfer=transfer.id,
                    product_variant=variant_id,
                    quantity=scaled_qty,
                    sale_line=line.id,
                    # A kit ships as its components, so the kit line's own wording has no
                    # other row to land on. Repeated across the components rather than lost.
                    description=wording,
                )

        # Confirm the transfer — skip reservation if setting is disabled
        auto_reserve = await get_param("inventory_auto_reserve_on_confirm")
        if auto_reserve is False:
            await transfer.with_ctx(skip_reservation=True).action_confirm()
        else:
            await transfer.action_confirm()

    async def _cancel_deliveries(self):
        """Cancel related delivery orders."""
        env = env_ctx.get()
        Transfer = get_model("Transfer")

        transfers = await Transfer.filter(
            origin=self.name,
            state__nin=["Done", "Cancelled"],
        ).all()

        for transfer in transfers:
            await transfer.action_cancel()


async def _delivery_ids_for_orders(orders):
    """`{order id: [transfer ids in flow order]}` for a whole page of orders, in ONE query.

    Every leg of a delivery flow carries a `sale_order` foreign key: the order sets it on
    the leg it raises, and `Transfer.flow_carried_values` carries it onto each following
    hop and every backorder. So the flow that used to be reconstructed by walking
    `origin_transfer` hop by hop, a query per level, is a single indexed lookup.

    Walking it cost five queries for one order, and a list showing the Deliveries column
    paid that per row. This is one query for the whole page.

    Two things make the cheap form exact rather than merely close, and both are pinned by
    `TestDeliveriesCountAgainstOrigin`:

      * The walk deliberately counts the INTERNAL pick and pack legs of a multi-step
        delivery, so this must not filter by direction — an Outbound filter finds only the
        shipment and reports 1 where the flow has 3.
      * A return's receipt hangs off the same sale lines, and counting it would report
        "Deliveries 2" for an order that shipped once and took one back. It is excluded by
        construction: a receipt is raised by the RETURN document, which never sets this
        key, so it is not part of the order's delivery flow.

    An unsaved order has no id to match and no deliveries either.
    """
    Transfer = get_model("Transfer")

    order_ids = [order.id for order in orders if order.id]
    if not order_ids:
        return {order.id: [] for order in orders}

    with elevate():
        # Reading Transfer is a trusted cross-domain read, as everywhere else in this
        # bridge: the legs belong to the order's own warehouse, and the count is a fact
        # about the order rather than a window into stock.
        legs = (
            await Transfer.filter(sale_order__in=order_ids)
            .skip_calculated_fields()
            .order_by("id ASC")
            .all()
        )

    # Grouped by order, then put back into FLOW order — root leg first, each slot in full
    # (the original then its backorders), then whatever those legs feed. The ids alone are
    # not that order: a backorder is raised later and so sorts after the leg it splits,
    # while the flow runs it as part of an earlier hop. Callers depend on this — the
    # Deliveries link lists the legs in the order the goods travel, and a test that walks
    # the flow hop by hop validates them in sequence.
    #
    # No further queries: the lookup above already returned every leg of every flow, so the
    # ordering walk runs over records in hand.
    per_order = {order.id: [] for order in orders}
    for leg in legs:
        if leg.sale_order_id in per_order:
            per_order[leg.sale_order_id].append(leg)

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
