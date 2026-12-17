# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


async def _resolve_putaway(dest_location, product, product_variant, quantity):
    """Apply putaway rules to dest_location. Returns the storage location to use.

    If no rule matches, returns dest_location unchanged.
    """
    if not dest_location:
        return dest_location
    StorageRule = get_model("StorageRule")
    putaway_dest = await StorageRule.find_storage_location(
        trigger_location=dest_location,
        product=product,
        product_variant=product_variant,
        quantity=quantity,
    )
    return putaway_dest or dest_location


class TransferPlan(Model):
    """
    Transfer plan - demand-level line for transfers.

    TransferPlan represents what needs to be moved (product + quantity), shown
    to users in Draft state. On confirm, plans "explode" into TransferLines
    which are the operation-level records with specific stock levels, lots, and
    reservations.

    This separation provides:
    - Simple user interface in Draft (just product + qty)
    - Detailed operation records on confirm (lots, stock levels, reservations)
    - Clean architecture for backorders and partial fulfillment
    - Easy integration with SO/PO (they create plans, not lines)

    Lifecycle:
    1. Created in Draft (by user or from SO/PO)
    2. On confirm: explodes into TransferLine(s) with reservations
    3. Plans persist for reference and potential re-explosion on edit
    """

    _verbose_name = "Transfer Plan"
    _name_field = "product_variant"
    _order_by = ["sequence ASC", "id ASC"]

    transfer = ManyToOne(
        "Transfer",
        related_name="plans",
        required=True,
        description="Transfer",
        on_delete="CASCADE",
        # Allocation is searched by the order a row belongs to ("WH/OUT/41").
        searchable=True,
    )

    # Related field for view conditions
    transfer_state = Char(
        max_length=20,
        description="Transfer State",
        related_field="transfer__state",
        store=False,
    )

    sequence = Integer(default=10, description="Sequence")

    # Core demand: what product and how much
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="transfer_plans",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        hint="The product variant to transfer.",
    )

    # Related field to product template
    product = ManyToOne(
        "Product",
        related_name="transfer_plans",
        description="Product Template",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
    )

    # What the document this demand came from says about these goods BEYOND naming them —
    # "ENGRAVED: Happy Birthday Bob", a finish, a spec. That is the whole reason a picker
    # must not grab a shelf unit, and nothing else on the row can express it. Stored, not
    # derived: it is the ordering party's words, not the catalogue's. Blank on a demand
    # nobody wrote anything specific for, which is every plain restock — see
    # `demand_description` for why the product's own name never lands here.
    description = Text(
        description="Description",
        hint="What the source document says about these goods beyond naming them.",
    )

    # The product's tracking mode surfaced on the demand row, for the same reason the
    # operation line carries one: a M2O serializes only {id, name}, so the lot cell's
    # per-row rules cannot reach `product_variant__product__tracking` on their own.
    tracking = Selection(
        choices=["None", "Lot", "Serial"],
        description="Tracking",
        related_field="product_variant__product__tracking",
        store=False,
        readonly=True,
    )

    # Packs × pack size when the row counts in packs (`compute_from_packaging`); otherwise
    # whatever the caller says.
    quantity = Float(
        precision="uom__rounding",
        description="Quantity",
        suffix_field="uom",
        hint="Planned quantity to move",
        calculate="compute_from_packaging",
        store=True,
        readonly=False,
    )

    # Acquisition unit cost to capitalize when this plan is received, in company
    # currency (e.g. the net purchase price set by a PO). FIFO/Average valuation
    # uses it so incoming stock is valued at what was actually paid rather than a
    # stale standing cost; Standard costing ignores it (values at standard cost).
    # 0.0 means "not supplied" — the cost engine falls back to the product cost.
    unit_cost = Monetary(
        default=0.0,
        description="Acquisition Unit Cost",
        currency_field="transfer__company__currency",
        hint="Unit cost to capitalize on receipt (company currency). Used by "
        "FIFO/Average costing; Standard costing values at the product's standard cost.",
    )

    uom = ManyToOne(
        "UoM",
        related_name="transfer_plans",
        description="Unit of Measure",
        on_delete="RESTRICT",
        calculate="compute_uom",
        store=True,
        readonly=False,
    )

    # Optional per-line route override. When set, this route wins over
    # product/warehouse routes during chain resolution. Used by SO/MO lines
    # to force a specific flow (e.g. drop-ship one line on an otherwise
    # standard order).
    route = ManyToOne(
        "Route",
        related_name="transfer_plans",
        description="Route Override",
        on_delete="SET NULL",
        hint="Optional route to use for this line. Overrides product/warehouse routes.",
    )

    # Optional lot hint (for receipts where user knows the lot upfront)
    lot = ManyToOne(
        "Lot",
        related_name="transfer_plans",
        description="Lot/Serial",
        on_delete="RESTRICT",
        hint="Optional: specific lot to use. For outbound, auto-selected by FIFO/FEFO.",
        filter="Q(product__variants=product_variant)",
    )

    # A new line STARTS on the transfer's own locations and is edited from there, rather
    # than sitting blank and silently meaning "whatever the header says". The old lazy
    # fallback (`plan.x or transfer.x`, still applied at explosion for lines written by
    # code) left the grid showing empty cells the user had no way to read as inherited —
    # and hid a header with no location at all until Mark Done refused to move anything.
    source_location = ManyToOne(
        "Location",
        related_name="transfer_plans_source",
        description="Source Location",
        on_delete="SET NULL",
        default=lambda self: self._default_source_location(),
        hint="Where the goods are taken from. Defaults to the transfer's source location.",
        filter="Q(location_type__neq='Group')",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="transfer_plans_dest",
        description="Destination Location",
        on_delete="SET NULL",
        default=lambda self: self._default_dest_location(),
        hint="Where the goods are put away. Defaults to the transfer's destination location.",
        filter="Q(location_type__neq='Group')",
    )

    # Owner tracking (consignment)
    owner = ManyToOne(
        "Contact",
        related_name="transfer_plans_owner",
        description="Owner",
        on_delete="SET NULL",
        hint="Owner of the stock for consignment flows",
    )

    # Product packaging support
    packaging = ManyToOne(
        "ProductPackaging",
        related_name="transfer_plans",
        description="Packaging",
        on_delete="SET NULL",
        hint="Product packaging unit (e.g., Box of 12)",
        filter="Q(product__variants=product_variant)",
    )
    packaging_qty = Float(
        precision=3,
        description="Packs",
        hint="Number of packs. Quantity = packs × pack size.",
        # A count of PACKS — no unit after it. The Packaging cell beside it names the pack,
        # and the product's unit belongs to the quantity this multiplies out to.
        calculate="compute_from_packaging",
        store=True,
        readonly=False,
    )

    # Whether this row's product offers a pack level, surfaced so the grid's per-row rule
    # can read it — a M2O serializes only {id, name}, so a rule cannot reach
    # `product_variant__product__packagings` on its own.
    has_packagings = Boolean(
        default=False,
        calculate="compute_has_packagings",
        store=False,
        description="Has Packagings",
        hint="The product offers at least one packaging.",
    )

    # Origin document reference (e.g., from SaleOrderLine)
    #
    # `clone=False`, like every other link back to the document that raised this demand
    # (`sale_line`, `purchase_line`, `manufacturing_order`, added by their own modules): a
    # duplicated transfer is new demand a user typed, and a copy still pointing at the
    # original's source would read as a second delivery for goods already being shipped.
    # `demand_link_vals()` is the opposite case and unaffected — a backorder or return IS
    # the same demand continuing, so it carries these links across deliberately.
    origin_model = Char(
        max_length=100,
        description="Origin Model",
        hint="Model name of the source record (e.g., SaleOrderLine)",
        readonly=True,  # set by the document that raised the demand, never by hand
        clone=False,
    )
    origin_id = Integer(
        nullable=True,
        description="Origin ID",
        hint="Record ID of the source record",
        readonly=True,  # set by the document that raised the demand, never by hand
        clone=False,
    )

    # Computed fields
    exploded_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Exploded Qty",
        calculate="compute_line_totals",
        store=False,
        hint="Quantity that has been exploded into TransferLines",
        suffix_field="uom",
    )
    shortfall = Float(
        default=0.0,
        precision="uom__rounding",
        description="Not Yet Lined",
        calculate="compute_line_totals",
        store=False,
        hint="Demand with no operation line yet. Answers 'is there anything left to turn "
        "into work' — NOT 'is anything held', which is `unreserved_quantity`.",
    )
    # Held vs merely lined — two different questions that `exploded_quantity` alone was
    # answering for both, wrongly. A line exists for every unit that has to move, whether or
    # not stock is behind it, so counting rows says nothing about whether the goods are
    # secured: a delivery waiting on a purchase read as fully covered and showed READY.
    #
    # A line holds at most one reservation and carries that reservation's quantity (the
    # invariant `_sync_reservation_to_lot` maintains), so summing `planned_qty` over the
    # lines that HAVE one is the held figure, at no extra query.
    reserved_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Reserved",
        calculate="compute_line_totals",
        store=False,
        hint="Demand with stock actually held for it.",
        suffix_field="uom",
    )
    unreserved_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Awaiting Stock",
        calculate="compute_line_totals",
        store=False,
        hint="Demand with no stock held for it yet — what Reserve, the supply order and "
        "the Ready/Waiting badge all actually care about.",
        suffix_field="uom",
    )
    done_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Done",
        suffix_field="uom",
        calculate="compute_line_totals",
        store=False,
    )
    # How much of what was asked for is held, in ONE reading — "1.83/2 Dozens". The
    # operation rows on a transfer that reserves exist only for stock held, so this is the
    # one place the gap between demand and stock is shown. Blank where nothing is ever held
    # (a receipt, a return coming in, a type that reserves nothing): there it would report
    # an absence that is not a shortfall.
    reserved_summary = Char(
        max_length=64,
        readonly=True,
        calculate="compute_reserved_summary",
        store=False,
        description="Reserved",
        hint="How much of this demand has stock held for it.",
    )
    # The same as a colour: nothing held red, part of it orange, all of it green.
    reserved_color = Char(
        max_length=16,
        readonly=True,
        calculate="compute_reserved_summary",
        store=False,
        description="Reserved Status Colour",
    )

    async def _parent_transfer(self):
        """The transfer this line hangs off, as it stands right now — saved or not.

        The new-line grid posts the OPEN FORM's values under the parent key, so a line
        added before the transfer has ever been saved still sees the locations the user
        just picked on it. A line created from code reaches the same record by FK.
        """
        # One call for both: what the form posted is the answer as it stands (a relation
        # already held is not reloaded), and a line made from code loads it by its FK.
        await self.fetch_related("transfer__source_location", "transfer__dest_location")
        return self.transfer

    async def _default_source_location(self):
        transfer = await self._parent_transfer()
        return transfer.source_location if transfer else None

    async def _default_dest_location(self):
        transfer = await self._parent_transfer()
        return transfer.dest_location if transfer else None

    async def demand_description(cls, description, variant):
        """The part of a source line's description that the product's name does not already say.

        A sale or purchase line's description OPENS with the product identity
        ("[SKU] Name (attributes)") and only then adds anything of its own. Storing it whole
        would print the product's name a second time under itself on every slip — and, worse,
        hand that customer-facing text to documents that compose their own: a vendor PO raised
        to cover a sale line took the SALE description and lost the purchase one.

        So the identity prefix is dropped and what remains is stored. Non-empty then means
        exactly one thing — somebody said something specific about these goods — which is the
        signal every downstream document wants, and the only one it can safely forward.

        Returns None when the line said nothing beyond naming the product.
        """
        text = (description or "").strip()
        if not text or variant is None:
            return None
        await variant.get_display_name()
        identity = (variant.display_name or variant.name or "").strip()
        if identity and text.startswith(identity):
            text = text[len(identity):].strip()
        return text or None

    @Model.calculate()
    async def compute_line_totals(self):
        """Exploded quantity, shortfall and done quantity — all three off ONE read.

        They are the same two sums over the same TransferLine rows, so they are derived
        together, for the WHOLE recordset, in a single query. Three separate per-record
        computes cost three aggregate round-trips per plan (and `shortfall` re-ran the
        exploded sum on top of the one the field's own compute had already done), which is
        what made reading a handful of plans — a sale line's stock indicator, a transfer
        form, a manufacturing order's availability — cost dozens of queries.
        """
        TransferLine = get_model("TransferLine")
        plan_ids = [record.id for record in self if record.id]
        planned = {}
        done = {}
        reserved = {}
        if plan_ids:
            # Stored columns only — the lines' own computed fields are not read here, and
            # hydrating them would put this method right back into a per-row cascade.
            # `reservation` rides along as an FK id and is what separates "this unit has a
            # row" from "this unit has stock behind it".
            lines = await (
                TransferLine.filter(transfer_plan__in=plan_ids)
                .skip_calculated_fields()
                .with_fields("transfer_plan", "planned_qty", "done_qty", "reservation")
                .all()
            )
            # Holding a reservation is not the same as that reservation still holding stock:
            # releasing one leaves the line's FK pointing at it, so counting the FK alone
            # reported a released claim as held. One extra query for the whole page — not
            # per row — settles which of them are live.
            claim_ids = {line.reservation_id for line in lines if line.reservation_id}
            live = set()
            if claim_ids:
                StockReservation = get_model("StockReservation")
                live = set(
                    await StockReservation.filter(
                        id__in=list(claim_ids), state__in=["Reserved", "Partially Consumed"]
                    ).values_list("id", flat=True).all()
                )
            for line in lines:
                pid = line.transfer_plan_id
                qty = line.planned_qty
                planned[pid] = planned.get(pid, 0.0) + qty
                done[pid] = done.get(pid, 0.0) + line.done_qty
                if line.reservation_id in live:
                    reserved[pid] = reserved.get(pid, 0.0) + qty

        for record in self:
            exploded = planned.get(record.id, 0.0)
            held = reserved.get(record.id, 0.0)
            record.exploded_quantity = exploded
            record.shortfall = max(0, record.quantity - exploded)
            record.reserved_quantity = held
            record.unreserved_quantity = max(0, record.quantity - held)
            record.done_qty = done.get(record.id, 0.0)

    @Model.calculate("quantity", "uom", "transfer")
    async def compute_reserved_summary(self):
        # Held quantities for the whole page in one aggregate (see compute_line_totals).
        await get_model("TransferPlan").compute_line_totals(self)
        # Everything `_reserves_stock` reads, for the page at once, so the per-transfer
        # answer below is served from what is already loaded.
        await self.fetch_related("uom", "transfer__transfer_type", "transfer__source_location")
        reserves = {}
        for record in self:
            transfer = record.transfer
            if transfer is None or not record.id:
                record.reserved_summary = ""
                record.reserved_color = ""
                continue
            if transfer.id not in reserves:
                reserves[transfer.id] = await transfer._reserves_stock()
            if not reserves[transfer.id]:
                record.reserved_summary = ""
                record.reserved_color = ""
                continue
            # At the unit's own precision: 22 units of a Dozen demand read 1.83, not 1.83333.
            rounding = record.uom.rounding if record.uom else None
            demand = round_float(record.quantity, rounding=rounding)
            held = round_float(min(record.reserved_quantity, record.quantity), rounding=rounding)
            unit = record.uom.name if record.uom else ""
            record.reserved_summary = f"{held:g}/{demand:g} {unit}".strip()
            if held <= 0:
                record.reserved_color = "red"
            elif held < demand:
                record.reserved_color = "orange"
            else:
                record.reserved_color = "green"

    async def demand_link_vals(self):
        """The demand-origin links to carry onto a plan DERIVED from this one.

        A derived plan is the same demand, moved or reversed: a backorder's
        remainder, or a return that sends part of it back. It must keep pointing at
        the document line that raised it, otherwise the source document loses the
        transfer entirely — its delivered/received quantity stops updating, its
        "Deliveries" button stops counting it, and a later quantity change can no
        longer reach the open demand.

        Base inventory knows nothing about sales/purchase/manufacturing, so this
        returns nothing. Each bridge that hangs a document-line FK on TransferPlan
        extends it by CHAINING (`vals = await super().demand_link_vals()`) — the
        fragments compose, so a plan carries every link that applies to it.
        """
        return {}

    @Model.ui_effect("product_variant")
    async def on_product_variant_change(self):
        """A pack of the previous product no longer applies, and the lot cell reads the new
        product's tracking. (The unit follows the product through `compute_uom`, on every
        path.)

        `tracking` is a non-stored mirror the lot cell's `not_applicable` rule reads off the
        row. Whether the effect reports it back is best effort: unreported, the new row keeps
        its pre-pick value and `Q(tracking='None')` reads false, which leaves the lot cell
        editable — the safe direction — and the next fetch corrects it.
        """
        if not self.product_variant:
            self.tracking = "None"
        else:
            await self.fetch_related("product_variant", "product_variant__product")
            product = self.product_variant.product
            if product:
                self.tracking = product.tracking or "None"
        self.packaging = None
        self.packaging_qty = 0

    @Model.calculate("product_variant")
    async def compute_uom(self):
        """The product's own unit, unless the caller names one (an editable compute)."""
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom"
        )
        for plan in self:
            variant = plan.product_variant
            product = variant.product if variant else None
            plan.uom = product.uom if product else None

    @Model.calculate("packaging", "packaging_qty")
    async def compute_from_packaging(self):
        """Packs × pack size, when the row counts in packs — on every path, not only the grid.

        Choosing a pack means one of them until told otherwise. A row without a pack (nearly
        every row) keeps the quantity it was given; a quantity written on its own is never
        recounted from packs — only a change of pack or pack count derives it again.
        """
        await self.fetch_related("packaging")
        for plan in self:
            if not plan.packaging:
                plan.packaging_qty = plan.packaging_qty
                plan.quantity = plan.quantity
                continue
            plan.packaging_qty = plan.packaging_qty or 1.0
            plan.quantity = (plan.packaging.qty or 1) * plan.packaging_qty

    @Model.calculate("product_variant")
    async def compute_has_packagings(self):
        """One query for the whole grid, not one per row."""
        records = list(self)
        for record in records:
            record.has_packagings = False

        variants = [r.product_variant_id for r in records if r.product_variant_id]
        if not variants:
            return

        rows = await get_model("ProductVariant").filter(id__in=variants).all()
        product_by_variant = {v.id: v.product_id for v in rows}
        products = {pid for pid in product_by_variant.values() if pid}
        if not products:
            return

        packs = await get_model("ProductPackaging").filter(
            Q(product__in=list(products)) & Q(active=True)
        ).all()
        # A pack pinned to another variant is not this row's to use.
        offered = {(pack.product_id, pack.product_variant_id) for pack in packs}

        for record in records:
            product_id = product_by_variant.get(record.product_variant_id)
            if not product_id:
                continue
            record.has_packagings = any(
                pid == product_id and (vid is None or vid == record.product_variant_id)
                for pid, vid in offered
            )

    # =========================================================================
    # UoM BOUNDARY
    #
    # Two different units meet on this record, and mixing them silently is the bug
    # these two helpers exist to prevent:
    #
    #   * STOCK is measured in the VARIANT's own UoM. `StockLevel.quantity` and
    #     `StockReservation.quantity` are always in it — `StockReservation.uom` is a
    #     `related_field` onto `product_variant__uom` and says so, and
    #     `StockLevel.reserved_quantity` / `ProductVariant.reserved_quantity` sum those
    #     rows straight into stock-UoM figures.
    #   * DEMAND is measured in this plan's OWN UoM — `quantity`, and the
    #     `planned_qty`/`done_qty` of the lines it explodes into, which carry `uom=plan.uom`.
    #
    # So a plan for 1 Dozen of a product stocked in Units is demand=1 and stock=12.
    # Handing the demand number straight to `StockReservation.reserve_stock` (which
    # measures against stock levels) reserved 1 unit for a 12-unit pick: stock read as
    # 11x more available than it was, the plan's shortfall netted to zero, the delivery
    # went Ready holding a twelfth of what it owed, and MTO procurement concluded it was
    # covered and raised nothing. Convert at the boundary, in both directions.
    # =========================================================================

    # A plan is demand or supply on the Replenishment screen: one appearing or going
    # re-projects its product. (`update` is deliberately not overridden — that would cost every
    # plan write its batched calculated fields; quantity edits are caught when the transfer is
    # confirmed or cancelled, when the screen opens, and by the daily run.)
    async def create(cls, records):
        result = await super().create(records)
        await get_model("ReplenishmentNeed").queue_refresh({plan.product_variant_id for plan in result})
        return result

    async def delete(cls, records):
        variants = {plan.product_variant_id for plan in records}
        result = await super().delete(records)
        await get_model("ReplenishmentNeed").queue_refresh(variants)
        return result

    async def get_qty_in_product_uom(self, qty: float = None) -> float:
        """Convert a quantity from this plan's UoM to the variant's stock UoM.

        Use for anything that touches stock: reserving, availability, procurement
        quantities. Mirrors `TransferLine.get_qty_in_product_uom`.
        """
        if qty is None:
            qty = self.quantity
        if qty == 0:
            return 0

        await self.fetch_related("uom", "product_variant")
        if not self.uom or not self.product_variant:
            return qty
        return await self.product_variant.to_stock_uom(qty, self.uom)

    async def qty_from_product_uom(self, qty: float) -> float:
        """Convert a stock-UoM quantity back into this plan's UoM.

        The inverse of `get_qty_in_product_uom`, for reporting how much of this plan's
        demand a reservation covers — the plan and its lines speak the plan's UoM.
        """
        if not qty:
            return qty or 0

        await self.fetch_related("uom", "product_variant")
        if not self.uom or not self.product_variant:
            return qty
        return await self.product_variant.from_stock_uom(qty, self.uom)

    async def packs_for(self, quantity):
        """The pack count `quantity` units represent on this plan's packaging.

        A plan can explode into several lines (one per reservation), so each line
        carries its own share rather than the plan's whole pack count — otherwise
        a demand split across two bins would read as double the packs.
        """
        if not self.packaging_id:
            return 0.0
        await self.fetch_related("packaging")
        pack_size = self.packaging.qty
        return (quantity or 0.0) / pack_size if pack_size else 0.0

    @Model.validate("quantity")
    async def validate_quantity(self):
        if self.quantity < 0:
            raise UserError("Quantity cannot be negative.")

    @Model.validate("lot", "product_variant")
    async def validate_lot_product_match(self):
        """Ensure lot belongs to the same product."""
        if self.lot and self.product_variant:
            await self.fetch_related("lot", "product_variant")
            await self.product_variant.fetch_related("product")
            await self.lot.fetch_related("product")

            if self.lot.product.id != self.product_variant.product.id:
                raise UserError(t("Lot '{lot}' belongs to a different product.", lot=self.lot.name))

    @Model.validate("packaging", "product_variant")
    async def validate_packaging_product_match(self):
        """Ensure packaging belongs to the same product."""
        if self.packaging and self.product_variant:
            await self.fetch_related("packaging", "product_variant")
            await self.product_variant.fetch_related("product")
            await self.packaging.fetch_related("product")

            if self.packaging.product.id != self.product_variant.product.id:
                raise UserError(t("Packaging '{packaging}' belongs to a different product.", packaging=self.packaging.name))

    @Model.validate("uom", "product_variant")
    async def validate_uom_category(self):
        """Ensure UoM is compatible with product's UoM."""
        if not self.uom or not self.product_variant:
            return

        await self.fetch_related("uom", "product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product

        if not product:
            return

        await product.fetch_related("uom")
        product_uom = product.uom

        if not product_uom:
            return

        if not await self.uom.is_compatible(product_uom):
            await self.uom.fetch_related("category")
            await product_uom.fetch_related("category")
            uom_cat = self.uom.category.name if self.uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                t(
                    "UoM '{uom}' ({uom_cat}) is not compatible with "
                    "product UoM '{product_uom}' ({product_cat}).",
                    uom=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom=product_uom.name,
                    product_cat=product_cat,
                )
            )

    async def explode(self, allow_partial=False):
        """
        Explode this plan into TransferLine(s) with reservations.

        Reserves for this plan and creates its lines in one call. A transfer confirming many
        plans asks `_explode_vals` for each instead and creates every line at once.

        Called during Transfer.action_confirm() for outbound transfers.
        Creates TransferLine records linked to specific stock levels via reservations.

        Args:
            allow_partial: If True, create lines for available stock even if
                          less than requested. If False, raise on insufficient stock.

        Returns:
            List of created TransferLine records

        Raises:
            UserError: If insufficient stock and allow_partial=False
        """
        vals = await self._explode_vals(allow_partial=allow_partial)
        if not vals:
            return []
        return list(await get_model("TransferLine").create(vals))

    async def _explode_vals(self, allow_partial=False):
        """What `explode` creates: reserves this plan's stock and returns the values of the
        lines that carry it — one per reservation — without creating them. Reservation stays per plan (one plan's hold
        changes what is free for the next); only the line writes are batched."""
        await self.fetch_related(
            "transfer", "product_variant", "uom", "lot", "owner", "source_location", "dest_location"
        )
        await self.transfer.fetch_related("transfer_type", "source_location", "dest_location")

        StockReservation = get_model("StockReservation")

        # Determine source location
        source_location = self.source_location or self.transfer.source_location

        # For receipts, no reservation needed - just create the line(s)
        if self.transfer.transfer_type.move_type == "Receipt":
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product

            # Apply putaway rules: route to the correct storage bin if a rule matches
            raw_dest = self.dest_location or self.transfer.dest_location
            dest = await _resolve_putaway(raw_dest, product, self.product_variant, self.quantity)

            # Serial-tracked: one line per unit (each serial = qty 1)
            if product and product.tracking == "Serial":
                lines = []
                qty = int(self.quantity)
                for _ in range(qty):
                    # Propagate lot only when qty=1 (single known serial pre-assigned)
                    line_lot = self.lot if qty == 1 else None
                    lines.append(dict(
                        transfer=self.transfer,
                        transfer_plan=self,
                        product_variant=self.product_variant,
                        planned_qty=1,
                        uom=self.uom,
                        lot=line_lot,
                        owner=self.owner,
                        source_location=self.source_location,
                        dest_location=dest,
                        description=self.description,
                        packaging=self.packaging_id,
                        packaging_qty=await self.packs_for(1),
                    ))
                return lines

            line = dict(
                transfer=self.transfer,
                transfer_plan=self,
                product_variant=self.product_variant,
                planned_qty=self.quantity,
                uom=self.uom,
                lot=self.lot,
                owner=self.owner,
                source_location=self.source_location,
                dest_location=dest,
                description=self.description,
                packaging=self.packaging_id,
                packaging_qty=await self.packs_for(self.quantity),
            )
            return [line]

        # For outbound/internal, reserve stock and create lines per reservation
        if not source_location:
            raise UserError(
                "Source location is required for outbound transfers. Set it on the transfer or on this line."
            )

        # Reserve stock - this finds stock levels and creates StockReservation records.
        # In the VARIANT's UoM: reserve_stock measures against stock levels, which never
        # speak this plan's UoM (see the UoM boundary note above).
        reservations = await StockReservation.reserve_stock(
            product_variant=self.product_variant,
            location=source_location,
            quantity=await self.get_qty_in_product_uom(),
            lot=self.lot,
            owner=self.owner,
            origin_model="Transfer",
            origin_id=self.transfer.id,
            origin_line_model="TransferPlan",
            origin_line_id=self.id,
            origin_reference=self.transfer.name,
            allow_partial=allow_partial,
            priority=self.transfer.priority,
        )

        if not reservations and not allow_partial:
            raise UserError(
                t(
                    "No stock available for {variant} "
                    "at {location}.",
                    variant=self.product_variant.name,
                    location=source_location.complete_name or source_location.name,
                )
            )

        # Create one TransferLine per reservation (1:1 mapping)
        # Each line uses the reservation's actual location since stock may come
        # from different warehouse locations than originally requested
        lines = []
        for reservation in reservations:
            await reservation.fetch_related("stock_level", "lot", "location")

            # Get lot from reservation (may differ from plan if FIFO/FEFO selected different)
            line_lot = reservation.lot or self.lot

            # Use the reservation's location - stock might be in WH/StockA, WH/StockB, etc.
            line_source_location = reservation.location or source_location

            # The line is labelled `uom=self.uom`, so its planned_qty has to be in that
            # UoM — the reservation is in the variant's. Packaging counts pack sizes of
            # the product, so it takes the stock-UoM figure. Identical numbers whenever
            # the two UoMs agree, which is every plan that has ever worked.
            line = dict(
                transfer=self.transfer,
                transfer_plan=self,
                product_variant=self.product_variant,
                planned_qty=await self.qty_from_product_uom(reservation.quantity),
                uom=self.uom,
                lot=line_lot,
                owner=self.owner,
                source_location=line_source_location,
                dest_location=self.dest_location or self.transfer.dest_location,
                reservation=reservation,
                description=self.description,
                packaging=self.packaging_id,
                packaging_qty=await self.packs_for(reservation.quantity),
            )
            lines.append(line)

        # Whatever could NOT be reserved gets no row. A row on a transfer that reserves is
        # a claim — what a picker takes from a shelf — and the uncovered part has no shelf
        # yet. It stays on this plan, which reports it ("1.83/2 Dozens"), and Reserve Stock
        # or the sweep gives it rows once stock is there to hold.
        return lines

    async def release_and_re_explode(self):
        """
        Release existing reservations and re-explode this plan.

        Called when a plan is edited after confirmation. This allows
        surgical updates without affecting other plans on the transfer.

        Returns:
            List of newly created TransferLine records
        """
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Find existing lines for this plan
        existing_lines = await TransferLine.filter(transfer_plan=self).all()

        # Release reservations for existing lines
        for line in existing_lines:
            await line.fetch_related("reservation")
            if line.reservation and line.reservation.state in ["Reserved", "Partially Consumed"]:
                await line.reservation.release()

        # Delete existing lines
        if existing_lines:
            await TransferLine.delete(existing_lines)

        # Rebuild them the way confirmation built them, by the one method that decides
        # what rows a demand starts with — so a re-explode never reserves on a transfer
        # that does not, nor helps a "To Order" plan to free stock.
        await self.fetch_related("transfer")
        await self.transfer.fetch_related("lines")
        vals = await self.transfer._plan_line_vals(self)
        if not vals:
            return []
        return list(await TransferLine.create(vals))
