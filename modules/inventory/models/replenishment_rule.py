# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, timedelta
import math


class ReplenishmentRule(Model):
    _verbose_name = "Replenishment Rule"
    _name_field = "product_variant"
    _track = True
    _order_by = ["product_variant ASC", "location ASC"]

    active = Boolean(default=True, description="Active")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="replenishment_rules",
        required=True,
        description="Product",
        on_delete="CASCADE",
        filter="Q(track_inventory=True)",
    )
    product = ManyToOne(
        "Product",
        related_name="replenishment_rules",
        description="Product",
        on_delete="CASCADE",
        related_field="product_variant__product",
        store=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="replenishment_rules",
        description="Unit of Measure",
        on_delete="RESTRICT",
        related_field="product_variant__product__uom",
        store=False,
    )
    location = ManyToOne(
        "Location",
        related_name="replenishment_rules",
        required=True,
        description="Location",
        on_delete="CASCADE",
        default=lambda self: self.get_default_location(),
        hint="Location to monitor and replenish",
        filter="Q(location_type='Storage')",
    )
    # The warehouse the location sits in (`compute_warehouse`), on every path.
    warehouse = ManyToOne(
        "Warehouse",
        related_name="replenishment_rules",
        description="Warehouse",
        on_delete="CASCADE",
        calculate="compute_warehouse",
        store=True,
        readonly=False,
    )
    # Reorder rule scoped to its warehouse — derive the company so the rule (and the
    # MRP/planning variants that inherit it) isolate per company.
    company = ManyToOne(
        "Company",
        related_name="replenishment_rules",
        description="Company",
        related_field="warehouse__company",
        on_delete="CASCADE",
    )

    # Thresholds
    minimum_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Minimum Quantity",
        hint="Reorder point - trigger replenishment when stock falls below this",
    )
    maximum_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Maximum Quantity",
        hint="Order up to this quantity",
    )
    quantity_multiple = Float(
        default=1.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Quantity Multiple",
        hint="Order in multiples of this quantity",
    )

    # How the shortfall is filled. One vocabulary, shared with the supply planner: Transfer
    # moves stock from `source_location` (inventory's own), Buy and Manufacture dispatch
    # through the product's Supply route — so a method is AVAILABLE exactly when some
    # installed module adds that action to `RouteStep.action` (purchase_inventory → Buy,
    # mrp → Manufacture). `available_replenish_methods` derives it from there; nothing
    # keeps a second list.
    replenish_method = Selection(
        choices=["Transfer", "Buy", "Manufacture"],
        default=lambda self: self._default_replenish_method(),
        max_length=20,
        description="Replenishment Method",
        hint="Buy raises a purchase order, Manufacture a manufacturing order, and Transfer "
        "moves the stock from the Source Location.",
    )
    source_location = ManyToOne(
        "Location",
        related_name="replenishment_rules_source",
        description="Source Location",
        on_delete="SET NULL",
        hint="Location to transfer stock from",
        filter="Q(location_type='Storage')",
    )

    # Whether the method is a choice at all: shown wherever more than one is available.
    show_replenishment_method = Boolean(
        default=False,
        description="Show Replenishment Method",
        calculate="compute_show_replenishment_method",
        store=False,
    )

    # Why the last attempt could not raise anything — the scheduled job's skip made visible.
    # Written when a run is refused (no source location, no vendor, no bill of materials…),
    # cleared by the next run that gets through. Without it the daily job passed over a
    # mis-configured rule in silence and the rule looked merely idle.
    replenishment_issue = Text(
        readonly=True,
        description="Last Run Problem",
        hint="Why the last replenishment attempt for this rule could not place an order.",
    )

    # Timing
    lead_days = Integer(
        default=0,
        description="Lead Time (days)",
        hint="Expected lead time for replenishment",
    )

    # Computed fields
    current_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Current Quantity",
        calculate="compute_current_qty",
        store=False,
    )
    forecasted_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Forecasted Quantity",
        calculate="compute_forecasted_qty",
        store=False,
    )
    needs_replenishment = Boolean(
        default=False,
        description="Needs Replenishment",
        calculate="compute_current_qty",
        track=True,
        store=True,
    )
    suggested_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Suggested Quantity",
        calculate="compute_suggested_qty",
        store=False,
    )

    async def get_default_location(self):
        """Get the default location (stock location of the company's main warehouse)."""
        warehouse = await self.get_default_warehouse()
        if warehouse:
            await warehouse.fetch_related("location_stock")
            return warehouse.location_stock
        return None

    async def get_default_warehouse(self):
        """The company's main warehouse — the rule's own company when it is known."""
        # Prefer the rule's own company (provided in create vals or set on an existing
        # record) so a rule raised for another company defaults to THAT company's
        # warehouse, not the creating user's (which crosses companies).
        company = None
        if self.company_id:
            await self.fetch_related("company")
            company = self.company
        if not company:
            company = await get_user_company(self)
        if company:
            return await get_model("Warehouse").main_for_company(company.id)
        return None

    def available_replenish_methods(cls):
        """The replenishment methods some installed module can actually carry out.

        Derived, not listed: a method is available when it is also a Supply action on
        `RouteStep` — base inventory owns Transfer, purchase_inventory adds Buy, mrp adds
        Manufacture. So installing Purchasing is what makes Buy a choice, with nothing here
        to keep in step.
        """
        supply_actions = set(get_model("RouteStep").get_fields()["action"].choices)
        return [m for m in cls.get_fields()["replenish_method"].choices if m in supply_actions]

    def _default_replenish_method(self):
        """Buy when purchasing is installed, else Transfer.

        A rule exists to keep stock topped up, and for most products that means buying
        more. The old fixed default of Transfer (with the method hidden) meant a rule made
        on screen could never raise a purchase — and with no Source Location, never
        anything at all.
        """
        return "Buy" if "Buy" in self.available_replenish_methods() else "Transfer"

    @Model.calculate("product_variant", "location", "minimum_qty")
    async def compute_current_qty(self):
        """Get current quantity at the location and check if replenishment needed."""
        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        for record in self:
            if not record.product_variant or not record.location:
                record.current_qty = 0
                record.needs_replenishment = False
                continue
            record.current_qty = await StockLevel.get_quantity(
                product_variant=record.product_variant,
                location=record.location,
            )
            # In memory only. Persisting the flag is NOT this method's job — see
            # `refresh_needs_replenishment`: calculating is a read, and a read must not write.
            record.needs_replenishment = record.current_qty < record.minimum_qty

    _PENDING_TRANSFER_STATES = ("Draft", "Waiting", "Ready", "In Progress")

    @Model.calculate("product_variant", "location")
    async def compute_forecasted_qty(self):
        """On hand + everything on its way in − everything on its way out, at the location.

        This is the figure a rule orders against, not on hand: sizing from on hand alone
        ignored the purchase order the last run had raised, so the daily job ordered the
        same shortfall again every day until the goods arrived — each time adding onto the
        still-draft order. Computed for the whole page at once (`_pending_supply`).
        """
        if self:
            await self._fill_forecast()

    async def _fill_forecast(self):
        """Set `current_qty` and `forecasted_qty` on every rule of the page.

        The one body both calculations share — a calculate method cannot be called on a
        set of several rules, and the suggested quantity needs the forecast first.
        """
        for record in self:
            await record.compute_current_qty()
        pending = await self._pending_supply()
        for record in self:
            key = (record.product_variant_id, record.location_id)
            record.forecasted_qty = record.current_qty + pending.get(key, 0.0)

    async def _pending_supply(self):
        """Net quantity still to arrive at each rule's location, in the product's unit.

        Returns ``{(variant_id, location_id): incoming − outgoing}``. Counts every open
        transfer (draft through in progress) by its demand rows less what is already done,
        so a draft receipt, a confirmed one and a half-received one each count exactly what
        is left of them. Documents that are not transfers yet — a purchase order still at
        RFQ, a manufacturing order — are added by the modules that own them through
        `_pending_supply_elsewhere`.
        """
        keys = {
            (rule.product_variant_id, rule.location_id)
            for rule in self
            if rule.product_variant_id and rule.location_id
        }
        if not keys:
            return {}
        variant_ids = sorted({vid for vid, _ in keys})
        location_ids = sorted({lid for _, lid in keys})
        states = list(self._PENDING_TRANSFER_STATES)
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        # (variant, location, uom) → signed quantity; converted to the product unit below.
        signed = {}

        def add(variant_id, location_id, uom_id, qty):
            if (variant_id, location_id) in keys and qty:
                bucket = (variant_id, location_id, uom_id)
                signed[bucket] = signed.get(bucket, 0.0) + qty

        for end, sign in (("dest_location", 1.0), ("source_location", -1.0)):
            plan_rows = (
                await TransferPlan.filter(
                    product_variant__in=variant_ids,
                    transfer__state__in=states,
                    **{f"transfer__{end}__in": location_ids},
                )
                .order_by()
                .annotate(qty=Sum("quantity"))
                .group_by("product_variant__id", f"transfer__{end}__id", "uom__id")
                .all()
            )
            for row in plan_rows:
                add(row["product_variant__id"], row[f"transfer__{end}__id"], row.get("uom__id"),
                    sign * (row.get("qty") or 0.0))
            done_rows = (
                await TransferLine.filter(
                    product_variant__in=variant_ids,
                    transfer__state__in=states,
                    **{f"transfer__{end}__in": location_ids},
                )
                .order_by()
                .annotate(qty=Sum("done_qty"))
                .group_by("product_variant__id", f"transfer__{end}__id", "uom__id")
                .all()
            )
            for row in done_rows:
                add(row["product_variant__id"], row[f"transfer__{end}__id"], row.get("uom__id"),
                    -sign * (row.get("qty") or 0.0))

        for (variant_id, location_id, uom_id), qty in (await self._pending_supply_elsewhere()).items():
            add(variant_id, location_id, uom_id, qty)

        return await self._in_product_units(signed)

    async def _pending_supply_elsewhere(self):
        """Supply on its way that is not a transfer yet — the extension seam.

        Returns ``{(variant_id, location_id, uom_id): quantity}`` for this page of rules.
        purchase_inventory adds purchase orders not yet confirmed (a confirmed one has a
        receipt, already counted); mrp adds open manufacturing orders. Base inventory knows
        no such documents.
        """
        return {}

    async def _in_product_units(self, signed):
        """Collapse ``{(variant, location, uom): qty}`` into the product's own unit."""
        variant_ids = sorted({vid for vid, _, _ in signed})
        if not variant_ids:
            return {}
        variants = await (
            get_model("ProductVariant")
            .filter(id__in=variant_ids)
            .prefetch_related("product", "product__uom")
            .all()
        )
        product_uom = {variant.id: variant.product.uom for variant in variants if variant.product}
        uom_ids = sorted({uid for _, _, uid in signed if uid})
        uoms = {uom.id: uom for uom in await get_model("UoM").filter(id__in=uom_ids).all()} if uom_ids else {}

        result = {}
        for (variant_id, location_id, uom_id), qty in signed.items():
            target = product_uom.get(variant_id)
            source = uoms.get(uom_id)
            if target and source and source.id != target.id:
                qty = await source.convert(qty, target)
            key = (variant_id, location_id)
            result[key] = result.get(key, 0.0) + qty
        return result

    @Model.calculate("current_qty", "forecasted_qty", "minimum_qty", "maximum_qty", "quantity_multiple")
    async def compute_suggested_qty(self):
        """What to order now: enough to bring the FORECAST back up to the maximum.

        Triggered when the forecast is below the minimum — so a shortfall already covered
        by an open purchase, transfer or manufacturing order raises nothing more.
        """
        if not self:
            return
        await self._fill_forecast()
        for record in self:
            position = record.forecasted_qty
            if position >= record.minimum_qty:
                record.suggested_qty = 0
                continue
            needed = record.maximum_qty - position
            if record.quantity_multiple and record.quantity_multiple > 0:
                record.suggested_qty = math.ceil(needed / record.quantity_multiple) * record.quantity_multiple
            else:
                record.suggested_qty = needed

    @Model.calculate()
    async def compute_show_replenishment_method(self):
        """The method is a choice wherever more than one is available."""
        choosable = len(get_model("ReplenishmentRule").available_replenish_methods()) > 1
        for record in self:
            record.show_replenishment_method = choosable

    @Model.calculate("location")
    async def compute_warehouse(self):
        """The warehouse the monitored location belongs to.

        It used to be the form's location effect alone, beside a default of the company's
        main warehouse — so a rule written through the API for a branch's shelf watched the
        branch's stock but reported, filtered and procured as the main warehouse. A location
        outside any warehouse leaves what the rule holds, else the main warehouse (asked
        once for the page, not per rule)."""
        await self.fetch_related("location", "location__warehouse")
        default = None
        for rule in self:
            warehouse = rule.location.warehouse if rule.location else None
            if not warehouse:
                warehouse = rule.warehouse
            if not warehouse:
                if default is None:
                    default = await rule.get_default_warehouse() or False
                warehouse = default or None
            rule.warehouse = warehouse

    @Model.validate("minimum_qty", "maximum_qty")
    async def validate_quantities(self):
        if self.minimum_qty < 0:
            raise UserError("Minimum quantity cannot be negative.")
        if self.maximum_qty < 0:
            raise UserError("Maximum quantity cannot be negative.")
        if self.maximum_qty < self.minimum_qty:
            raise UserError("Maximum quantity must be greater than or equal to minimum quantity.")

    async def refresh_needs_replenishment(cls, product_variant_ids=None, location_ids=None):
        """Recompute and persist `needs_replenishment` for the affected rules.

        The flag is stored because the "Needs Replenishment" filter is a SQL `WHERE` on the
        COLUMN — so it has to be right for rules nobody has opened. Its real input is stock
        quantity, which lives in another table with no relation path back to the rule, so no
        `@Model.calculate` dependency can ever mark it stale. It must be refreshed by
        whatever moved the stock, which is why `StockLevel` calls this and the reorder cron
        calls it unscoped as a safety net.

        This used to be attempted from inside `compute_current_qty` by writing the record it
        had just calculated. That made every list render write a row per line, and it still
        did not work: the filter reads the column directly, so a rule that fell below its
        minimum was invisible to the filter until somebody happened to open it.

        Scope it to the variants/locations that moved; omit both to sweep every active rule.
        Returns the number of rules whose flag actually changed.
        """
        filters = {"active": True}
        if product_variant_ids:
            filters["product_variant__in"] = list(product_variant_ids)
        if location_ids:
            filters["location__in"] = list(location_ids)
        # `skip_calculated_fields()` is load-bearing, not a speed-up. Reading
        # `needs_replenishment` normally RE-RUNS its calculate method, handing back the
        # freshly derived value rather than what is in the column — so the "has it changed?"
        # test below would compare the new answer against itself, conclude nothing changed,
        # and never write. Skipping hydration is what makes the stored value readable.
        rules = await cls.filter(**filters).skip_calculated_fields().all()
        if not rules:
            return 0

        variants = {rule.product_variant_id for rule in rules if rule.product_variant_id}
        locations = {rule.location_id for rule in rules if rule.location_id}
        on_hand = {}
        if variants and locations:
            rows = (
                await get_model("StockLevel")
                .filter(product_variant__in=list(variants), location__in=list(locations))
                .order_by()
                .annotate(qty=Sum("quantity"))
                .group_by("product_variant__id", "location__id")
                .all()
            )
            on_hand = {
                (row["product_variant__id"], row["location__id"]): (row.get("qty") or 0)
                for row in rows
            }

        below, above = [], []
        for rule in rules:
            if not rule.product_variant_id or not rule.location_id:
                continue
            quantity = on_hand.get((rule.product_variant_id, rule.location_id), 0)
            needs = quantity < rule.minimum_qty
            # Only what actually MOVED — an unconditional write would touch every rule on
            # every stock move and churn the table for no change.
            if needs and not rule.needs_replenishment:
                below.append(rule)
            elif not needs and rule.needs_replenishment:
                above.append(rule)

        if below:
            await cls.update(below, needs_replenishment=True)
        if above:
            await cls.update(above, needs_replenishment=False)
        return len(below) + len(above)

    async def _replenishment_candidates(cls):
        """The active rules the scheduled cron should attempt this run.

        The single override seam for the reorder-point cron: subclasses NARROW the
        candidate set here instead of reimplementing the resilient loop below (e.g.
        the supply-plan add-on excludes plan-managed rules). Keeping the loop in one
        place is deliberate — a duplicated loop is where per-rule isolation silently
        gets lost.
        """
        return await cls.filter(active=True).all()

    async def run_scheduled_replenishment(cls):
        """Cron job: process active replenishment rules.

        Resilient by construction. Each rule runs under its own savepoint, so one can't
        abort the sweep and a rule that fails half-way leaves nothing behind. A rule that
        can't be acted on as configured — Transfer with no Source Location, no Supply route,
        no vendor, no bill of materials — is not an ops incident, but it is not silent
        either: the reason is written on the rule (`replenishment_issue`), where whoever
        looks after it sees why nothing is arriving, and cleared by the next run that gets
        through. Only a genuinely unexpected failure is logged, aggregated — the first
        carries a traceback, the rest are counted — so a systemic bug can't flood the log.
        """
        # Safety net: stock movement refreshes the flag as it happens, so this only has to
        # catch anything that slipped through (a direct SQL write, a restore). Unscoped, and
        # it writes only the rules that actually changed.
        await cls.refresh_needs_replenishment()

        rules = await cls._replenishment_candidates()
        created = 0
        blocked = 0
        unexpected = 0
        traceback_logged = False

        for rule in rules:
            try:
                async with savepoint():
                    result = await rule._replenish()
            except UserError as error:
                blocked += 1
                await rule._note_replenishment_issue(str(error))
                continue
            except Exception:
                unexpected += 1
                if not traceback_logged:
                    logger.exception(
                        "Scheduled replenishment: rule #%s failed unexpectedly "
                        "(any further unexpected failures this run are counted, not logged)",
                        rule.id,
                    )
                    traceback_logged = True
                continue
            await rule._note_replenishment_issue(None)
            if result:
                created += 1

        if created or blocked or unexpected:
            logger.info(
                "Scheduled replenishment: %s order(s) created, %s rule(s) could not run "
                "(reason kept on each rule), %s unexpected error(s).",
                created,
                blocked,
                unexpected,
            )
        return created

    async def _note_replenishment_issue(self, message):
        """Record (or clear, with None) why this rule's last run could not place an order."""
        message = message or None
        if (self.replenishment_issue or None) != message:
            await self.update(replenishment_issue=message)

    async def action_run_replenishment(self):
        """The *Run Replenishment* button: raise the order that tops this rule back up.

        A rule that can't run as configured raises its reason to the user (the UserError
        from `_replenish`); a run that gets through clears any reason the scheduled job
        left on the rule. A shortfall already covered by supply on its way is reported,
        not met with silence.
        """
        document = await self._replenish()
        await self._note_replenishment_issue(None)
        if document is None:
            return {
                "type": "notify",
                "color": "blue",
                "message": t(
                    "Nothing to order: the stock on hand and on its way already reaches the "
                    "minimum."
                ),
            }
        await self.fetch_related("product_variant__product__uom")
        product = self.product_variant.product
        unit = product.uom.name if product and product.uom else ""
        return {
            "type": "notify",
            "color": "green",
            "message": t(
                "Replenishment raised for {quantity}.",
                quantity=f"{self.suggested_qty:g} {unit}".strip(),
            ),
        }

    async def _replenish(self):
        """Raise what this rule's method calls for — the one path the button and the job share.

        - Transfer: internal transfer from `source_location`.
        - Buy/Manufacture: dispatch through the product's Supply route, the same machinery
          "On Demand" demand uses (`_dispatch_supply_action`).

        Returns the created document, or None when the forecast needs nothing. Raises
        UserError, naming what to set up, when the rule cannot run as configured. Modules
        adding a method override this (mrp's Manufacture), never the button.
        """
        await self.compute_suggested_qty()

        if self.suggested_qty <= 0:
            return None

        if self.replenish_method == "Transfer":
            return await self._create_transfer()
        return await self._dispatch_via_supply_route(self.replenish_method)

    async def _dispatch_via_supply_route(self, action):
        """Find a Supply route step matching `action` and run the procurement.

        A short-lived carrier Transfer (one TransferPlan for the suggested qty) is the
        demand context `Transfer._dispatch_supply_action` takes — warehouse, company,
        due date, origin. It is deleted once the handler has run, so a run leaves only
        the document it raised, which it returns (the purchase or manufacturing order),
        or None when the handler had nothing to raise.
        """
        await self.fetch_related("product_variant", "location", "warehouse")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            raise UserError("Product is missing on this replenishment rule.")

        await product.fetch_related("routes")
        supply_routes = [r for r in (product.routes or []) if r.route_type == "Supply" and r.active]
        if not supply_routes:
            raise UserError(
                t(
                    "Product '{product}' has no Supply route assigned. "
                    "Assign one in the product's Inventory tab to enable {action} replenishment.",
                    product=product.name,
                    action=action,
                )
            )

        # Find the first route with a step matching the requested action
        matching_step = None
        for route in sorted(supply_routes, key=lambda r: r.sequence):
            steps = await route.get_applicable_steps(product=product)
            for step in steps:
                if step.action == action:
                    matching_step = step
                    break
            if matching_step:
                break

        if not matching_step:
            raise UserError(
                t(
                    "No Supply route step with action '{action}' found for product '{product}'.",
                    action=action,
                    product=product.name,
                )
            )

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        transfer_type = await TransferType.get_internal_transfer_type(warehouse=self.warehouse)
        if not transfer_type:
            raise UserError("Internal transfer type not found.")

        await self.product_variant.get_display_name()
        # The stub carries this rule's own lead time as the date the replenishment is
        # due to land, which is what the Buy/Manufacture handlers schedule against —
        # otherwise a reorder rule produced a purchase order and a manufacturing order
        # both dated today, however long the rule says its replenishment actually takes.
        stub = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            # Source = destination: the carrier moves nothing (Buy/Manufacture come from no
            # location of ours), so even while it exists it nets to zero in the forecast.
            source_location=self.location,
            dest_location=self.location,
            scheduled_date=utc_now() + timedelta(days=self.lead_days),
            origin=f"Replenishment for {self.product_variant.display_name}",
        )
        plan = await TransferPlan.create(
            transfer=stub,
            product_variant=self.product_variant,
            quantity=self.suggested_qty,
            uom=self.uom,
        )

        # Procurement cascade (Buy -> PurchaseOrder / Manufacture -> ManufacturingOrder) —
        # models owned by purchase/mrp the inventory/planning user has no write access to.
        # Trusted side-effect of running the replenishment rule; elevate just the dispatch.
        #
        # The carrier is removed once the handler has run, whatever the outcome. It only
        # hands the handlers their context — warehouse, company, due date, origin TEXT —
        # and nothing they create keeps a reference to it or its plan (the order's Source
        # is a copy of the origin string). Left behind it was a Draft internal transfer
        # that would never move anything, one per run, filling the transfer lists.
        try:
            with elevate():
                return await stub._dispatch_supply_action(matching_step, product, [plan])
        finally:
            with elevate():
                await stub.delete()

    async def _create_transfer(self):
        """Create an internal transfer for replenishment."""
        env = env_ctx.get()

        if not self.source_location:
            raise UserError(
                t(
                    "Set a Source Location to transfer the stock from, or choose another "
                    "Replenishment Method."
                )
            )
        if self.source_location_id == self.location_id:
            raise UserError(
                t(
                    "The Source Location is the location this rule refills. Choose another "
                    "one, or another Replenishment Method."
                )
            )

        await self.fetch_related("source_location", "product_variant", "location")

        # Check availability at source location before creating transfer
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        source_available = (
            await StockLevel.filter(
                product_variant=self.product_variant,
                location=self.source_location,
            ).sum("quantity")
            or 0
        )

        # Query StockReservation directly (reserved_quantity is computed, not stored)
        reserved_total = (
            await StockReservation.filter(
                product_variant=self.product_variant,
                location=self.source_location,
                state__in=["Reserved", "Partially Consumed"],
            ).sum("quantity")
            or 0
        )

        consumed_total = (
            await StockReservation.filter(
                product_variant=self.product_variant,
                location=self.source_location,
                state__in=["Reserved", "Partially Consumed"],
            ).sum("quantity_consumed")
            or 0
        )

        source_reserved = reserved_total - consumed_total

        available_qty = source_available - source_reserved

        if available_qty <= 0:
            await self.product_variant.get_display_name()
            raise UserError(
                t(
                    "No available stock of '{variant}' at "
                    "source location '{location}'. "
                    "Cannot create replenishment transfer.",
                    variant=self.product_variant.display_name,
                    location=self.source_location.complete_name,
                )
            )

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        # Get internal transfer type
        transfer_type = await TransferType.get_internal_transfer_type(warehouse=self.warehouse)
        if not transfer_type:
            raise UserError("Internal transfer type not found.")

        # Create transfer
        await self.product_variant.get_display_name()
        transfer = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            source_location=self.source_location,
            dest_location=self.location,
            origin=f"Replenishment for {self.product_variant.display_name}",
        )

        # Add plan
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=self.suggested_qty,
        )

        return transfer
