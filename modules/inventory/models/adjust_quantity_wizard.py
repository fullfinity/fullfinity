# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import compare, is_zero

# The quant rows a plain adjustment can move: company-owned, unpackaged stock sitting
# in a location that physically holds goods. Consignment (owner) and packaged stock live
# on their own rows that an adjustment naming neither would not touch, and the virtual
# locations (customer, supplier, production, …) are booking counterparts, not shelves.
_PHYSICAL_LOCATION_TYPES = ("Storage", "Group", "Transit")


class AdjustQuantityWizard(Model):
    """
    Correct one variant's on-hand count — one row per addressable quant.

    On-hand is not a single number: it is spread over one row per (location, lot). So the
    wizard opens as the grid of the rows the product actually occupies — the same rows the
    Stock Levels list shows — and the user counts each one. That is the shape of the job:
    a serial-tracked product with ten serials is ten present/absent decisions, and a
    product in three bins is three counts, neither of which a single "New On Hand" field
    can express (it could only ever name one row while displaying the total of all of
    them).

    Confirming records one ``Adjustment`` TransferMove per changed row — the same audited
    path an inventory count uses — so the StockLedger, cost layers and the StockLevel
    projection stay consistent. It never writes ``StockLevel.quantity`` directly.

    Rows are validated as a set BEFORE anything is recorded, so a bad row (a missing
    lot, the same lot counted twice) stops the whole confirm rather than leaving half the
    grid applied.

    Adjusting several *products* at once is an Inventory Count, not this wizard: a count
    is the document for that job (a sheet, a freeze, a validation step), and rows for
    unrelated products in one modal have no shared "on hand" to reason about.
    """

    _transient = True
    _verbose_name = "Adjust Quantity"

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="adjust_quantity_wizards",
        required=True,
        on_delete="CASCADE",
        description="Product",
    )
    product = ManyToOne(
        "Product",
        related_name="adjust_quantity_wizards",
        related_field="product_variant__product",
        store=False,
        on_delete="CASCADE",
        description="Product Template",
    )
    tracking = Selection(
        choices=["None", "Lot", "Serial"],
        related_field="product_variant__product__tracking",
        store=False,
        description="Tracking",
    )
    uom = ManyToOne(
        "UoM",
        related_name="adjust_quantity_wizards",
        related_field="product_variant__product__uom",
        store=False,
        on_delete="SET NULL",
        description="Unit",
    )
    # Grid columns that depend on the PRODUCT (not on a config toggle) are gated on these,
    # resolved once at open time: a wizard is one product, so the answer is the same for
    # every row and a per-row rule would only re-derive it. The config gates
    # (`inventory_use_multi_locations`, `inventory_use_lots`) stay on the columns
    # themselves as `visible_setting`.
    is_serial = Boolean(
        default=False,
        description="Serial Tracked",
        hint="Serial rows are counted with a present/absent toggle — a serial is one unit.",
    )
    show_lot = Boolean(
        default=False,
        description="Lot Tracked",
    )
    show_location = Boolean(
        default=False,
        description="Show Location",
        hint="Every row needs something naming what it counts. The location is that "
        "column whenever there is more than one, and whenever there is no lot to name.",
    )
    lines = OneToMany(
        "AdjustQuantityWizardLine",
        related_name="wizard",
        description="Counted Rows",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Open on the variant's own quant rows, one grid row each."""
        defaults = await super()._default_get(context)
        context = context or {}

        StockLevel = get_model("StockLevel")

        # Two ways in: a product/variant form button (the variant is the active record, and
        # the grid opens on every countable row it has), or the Stock Levels list, whose
        # per-row action names the one quant clicked — it already knows the place and the
        # lot, so the grid opens on that row rather than making the user find it again
        # (see `StockLevel.action_adjust_quantity`).
        quants = []
        quant_ids = context.get("quant_ids") or []
        if quant_ids:
            quants = (
                await StockLevel.filter(id__in=quant_ids)
                .prefetch_related("product_variant", "location", "lot")
                .order_by("location ASC", "lot ASC")
                .all()
            )

        variant_id = context.get("active_id") or context.get("default_product_variant")
        if not variant_id and quants:
            variant_id = quants[0].product_variant.id if quants[0].product_variant else None
        if not variant_id:
            return defaults

        ProductVariant = get_model("ProductVariant")
        variant = (
            await ProductVariant.filter(id=variant_id)
            .prefetch_related("product", "product__uom")
            .first()
        )
        if not variant or not variant.product:
            return defaults
        product = variant.product
        tracking = product.tracking or "None"

        defaults["product_variant"] = variant
        defaults["product"] = product
        defaults["tracking"] = tracking
        defaults["uom"] = product.uom
        Configuration = get_model("Configuration")
        multi_location = bool(await Configuration.get_config("inventory_use_multi_locations"))
        use_lots = bool(await Configuration.get_config("inventory_use_lots"))

        defaults["is_serial"] = tracking == "Serial"
        # Tracked AND the lots feature switched on — the lot cells carry the same config
        # gate declaratively, so this has to agree with them or the row would be left with
        # no column naming it.
        defaults["show_lot"] = tracking in ("Lot", "Serial") and use_lots
        # A row of bare numbers reads as nothing at all — the grid always leads with a
        # column that says what the row counts. The lot is that column when there is one;
        # otherwise the location is, even in a single-location setup where it is the same
        # value on every row.
        defaults["show_location"] = multi_location or not defaults["show_lot"]

        if not quants:
            quants = await cls._loose_quants(variant)

        Line = get_model("AdjustQuantityWizardLine")
        rows = []
        for quant in quants:
            rows.append(
                await Line.new(
                    cls._row_vals(quant, product, defaults["show_lot"]),
                    init_mode=False,
                    _skip_defaults=True,
                )
            )

        if not rows:
            # A product with nothing on hand anywhere still needs a row to count into —
            # the location it would be counted at (which is the only one, whenever the
            # location picker is hidden).
            location = await cls._get_default_location()
            rows.append(
                await Line.new(
                    {
                        "location": location,
                        "lot": None,
                        "is_serial": tracking == "Serial",
                        "show_lot": defaults["show_lot"],
                        "product": product,
                        "is_existing": False,
                        "is_added": False,
                        "current_quantity": 0.0,
                        "counted_quantity": 0.0,
                        "in_stock": False,
                        "difference": 0.0,
                        "uom": product.uom,
                    },
                    init_mode=False,
                    _skip_defaults=True,
                )
            )

        defaults["lines"] = rows
        return defaults

    def _row_vals(cls, quant, product, show_lot):
        """One grid row for one existing quant.

        `counted` opens EQUAL to what's on hand, so an untouched row is a no-op and the
        user only types where reality differs from the books. (A return wizard defaults
        its quantity to 0 because it asks "how much comes back"; this one asks "what did
        you count", and the honest starting answer is the current figure.)
        """
        on_hand = quant.quantity
        return {
            # Records, not ids: a transient row is serialized straight to the client, so a
            # by-id reference would leave the location/lot cells with no name to render.
            "location": quant.location,
            "lot": quant.lot,
            "is_serial": (product.tracking or "None") == "Serial",
            "show_lot": show_lot,
            "product": product,
            "is_existing": True,
            "is_added": False,
            "current_quantity": on_hand,
            "counted_quantity": on_hand,
            "in_stock": on_hand > 0,
            "difference": 0.0,
            "uom": product.uom,
        }

    async def _loose_quants(cls, variant):
        """The rows this wizard can move: loose stock, physically held, non-zero.

        Zero rows are excluded deliberately. A quant row outlives its stock, so under
        serial tracking every unit ever received leaves one behind — listing them would
        bury the handful of units actually on hand under a graveyard of spent serials.
        Stock the books don't know about is added with a new row instead.
        """
        StockLevel = get_model("StockLevel")
        return (
            await StockLevel.filter(
                Q(product_variant=variant)
                & Q(owner__isnull=True)
                & Q(package__isnull=True)
                & Q(quantity__neq=0)
                & Q(location__location_type__in=list(_PHYSICAL_LOCATION_TYPES)),
            )
            .prefetch_related("location", "lot")
            .order_by("location ASC", "lot ASC")
            .all()
        )

    async def _get_default_location(cls):
        """The single stock location to count against when the picker is hidden.

        The acting company's main warehouse (`Warehouse.main_for_company`), else any
        internal storage location a warehouse owns. Never "any warehouse in the
        database": a warehouse always belongs to a company, so that fallback could only
        ever land in ANOTHER company's stock."""
        company = await get_user_company(cls)
        warehouse = None
        if company:
            warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse:
            await warehouse.fetch_related("location_stock")
            if warehouse.location_stock:
                return warehouse.location_stock
        # Last resort: any storage location that belongs to a warehouse — matching what the
        # picker offers. Plain `location_type="Storage"` also matches the warehouse-less
        # Input/Output the base data ships, and those sort FIRST by id, so an install whose
        # warehouse lookup came up empty would silently default every count into a location
        # no warehouse owns and no company scopes.
        Location = get_model("Location")
        return (
            await Location.filter(location_type="Storage", warehouse__isnull=False)
            .order_by("id ASC")
            .first()
        )

    async def action_confirm(self):
        """Record an adjustment move per changed row and close."""
        await self.fetch_related("product_variant", "lines")

        variant = self.product_variant
        if not variant:
            raise UserError("No product selected.")
        await variant.fetch_related("product", "product__uom")
        product = variant.product
        tracking = product.tracking or "None"
        rounding = product.uom.rounding if product.uom else None

        StockLevel = get_model("StockLevel")
        default_location = None
        seen = set()
        pending = []

        # Pass one: resolve and validate every row against the CURRENT books. Nothing is
        # recorded until the whole grid checks out — a grid that fails halfway through
        # would leave the count half-applied with no indication of where it stopped.
        for line in self.lines or []:
            await line.fetch_related("location", "lot", "reason")

            # The empty row a product with nothing on hand opens on is a place to count
            # into, not a count. Left untouched it says nothing, so it is skipped —
            # otherwise "open the wizard, add my own row, apply" would fail on tracked
            # goods, where that placeholder has no lot to name.
            if (
                not line.is_existing
                and not line.lot
                and not line.in_stock
                and is_zero(line.counted_quantity)
            ):
                continue

            location = line.location
            if not location:
                # The picker is hidden in single-location setups, so a row the user added
                # there names no location — it means the only one there is.
                default_location = default_location or await self._get_default_location()
                location = default_location
            if not location:
                raise UserError("Select a location on every row.")

            lot = line.lot
            if tracking == "None" and lot:
                # Untracked goods have no lotted stock — recording one would create a quant
                # keyed to a lot the product can never hold, which nothing downstream would
                # reserve, pick or clean up.
                raise UserError(
                    t(
                        "'{variant}' is not lot/serial tracked, so '{lot}' cannot be counted "
                        "against it.",
                        variant=variant.name,
                        lot=lot.name,
                    )
                )
            if tracking in ("Lot", "Serial") and not lot:
                raise UserError(
                    t(
                        "'{variant}' is lot/serial tracked — pick the lot/serial for the "
                        "row at '{location}'.",
                        variant=variant.name,
                        location=location.name,
                    )
                )

            key = (location.id, lot.id if lot else None)
            if key in seen:
                raise UserError(
                    t(
                        "'{lot}' is counted twice at '{location}'. Put the whole count on "
                        "one row.",
                        lot=lot.name if lot else variant.name,
                        location=location.name,
                    )
                )
            seen.add(key)

            # A serial row is decided by its toggle, so a quantity that is neither 0 nor 1
            # cannot have come from the grid — it is a caller counting a single physical
            # unit as several. Refuse it rather than quietly resolving it to the toggle,
            # which would apply a number nobody asked for.
            if tracking == "Serial" and (line.counted_quantity) not in (0.0, 1.0):
                raise UserError(
                    t(
                        "'{lot}' is a serial number — a single physical unit. Count it as "
                        "in stock or not, not {qty}.",
                        lot=lot.name if lot else variant.name,
                        qty=f"{line.counted_quantity:g}",
                    )
                )

            # `tracking` is read off the product, never the row's own `is_serial` flag:
            # that flag comes back from the client and only drives which cell the grid
            # shows.
            counted = await line.counted_units(serial=tracking == "Serial")
            if counted < 0:
                raise UserError("A counted quantity cannot be negative.")

            # Measure against the exact loose row the move will change, read fresh from the
            # books rather than trusting the figure the grid was opened with (stock can
            # have moved since). Consignment and packaged stock sit on their own rows and
            # this grid names neither, so including them would make the delta overshoot.
            current = await StockLevel.get_loose_quantity(variant, location, lot)
            if compare(counted, current, rounding=rounding) == 0:
                continue
            pending.append((location, lot, counted - current, line.reason))

        if not pending:
            return {
                "type": "close",
                "notify": t("Nothing to adjust — the counts match what's on hand."),
            }

        TransferMove = get_model("TransferMove")
        for location, lot, difference, reason in pending:
            # The reason is per row because the move is: one modal can hold a bin that was
            # damaged and a bin that was miscounted, and stamping both with one value would
            # file two findings as one event.
            origin = reason.name if reason else t("Manual Adjustment")
            if difference > 0:
                source_location, dest_location = None, location
            else:
                source_location, dest_location = location, None
            await TransferMove.record(
                product_variant=variant,
                quantity=abs(difference),
                source_location=source_location,
                dest_location=dest_location,
                move_type="Adjustment",
                lot=lot,
                origin=origin,
                allow_negative=True,
            )

        return {
            "type": "close",
            "reload": True,
            "notify": (
                t("On-hand updated.")
                if len(pending) == 1
                else t_plural("On-hand updated on {count} row.",
                     "On-hand updated on {count} rows.", count=len(pending))
            ),
        }


class AdjustQuantityWizardLine(Model):
    """One counted row of the adjust-quantity grid — an in-memory carrier, never persisted.

    A row IS a quant key: a location and (for tracked goods) a lot. Existing rows arrive
    with their key locked, because re-pointing one would leave its "on hand" and
    "difference" measuring something the row no longer names. A row the user adds is the
    opposite case — stock that is physically there but not in the books — so its key is
    open.
    """

    _transient = True
    _verbose_name = "Counted Row"

    wizard = ManyToOne(
        "AdjustQuantityWizard",
        related_name="lines",
        description="Wizard",
        on_delete="CASCADE",
    )
    location = ManyToOne(
        "Location",
        related_name="adjust_quantity_wizard_lines",
        description="Location",
        on_delete="CASCADE",
        hint="Storage location this row counts.",
        filter="Q(location_type='Storage') & Q(warehouse__isnull=False)",
    )
    lot = ManyToOne(
        "Lot",
        related_name="adjust_quantity_wizard_lines",
        description="Lot/Serial",
        on_delete="SET NULL",
        filter="Q(product=product)",
    )
    uom = ManyToOne(
        "UoM",
        related_name="adjust_quantity_wizard_lines",
        description="Unit",
        on_delete="SET NULL",
        filter="Q(category=product_uom_category)",
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="adjust_qty_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    # How this row is counted, inherited from the product the wizard is counting. Both
    # drive presentation only — which cell the grid offers, which fields the row's own
    # form shows — and the confirm never trusts either (see `action_confirm`).
    #
    # Computed from the parent rather than defaulted, because a row the user ADDS is built
    # by the client with no values of its own: it arrives carrying only the parent, and
    # without these it would open with no lot field on a serial product (nothing to name
    # the found unit with) and a quantity box where a toggle belongs.
    is_serial = Boolean(
        default=False,
        calculate="compute_tracking_flags",
        store=False,
        description="Serial Row",
    )
    show_lot = Boolean(
        default=False,
        calculate="compute_tracking_flags",
        store=False,
        description="Lot Tracked",
    )
    # The product being counted, carried on the row itself so the lot picker can filter to
    # its lots (and seed one it creates inline) from the grid cell AND from the row's own
    # form, neither of which can rely on reaching the parent.
    product = ManyToOne(
        "Product",
        related_name="adjust_quantity_wizard_lines",
        description="Product",
        on_delete="CASCADE",
        calculate="compute_tracking_flags",
        store=False,
    )
    is_existing = Boolean(
        default=False,
        description="Existing Quant",
        hint="True for a row that already exists in the books — its key is fixed.",
    )
    # Whether the USER put this row here, which is a different question from whether it is
    # backed by a quant: the scaffold row a product with no stock opens on is neither in the
    # books nor the user's, and deleting it would leave the grid with nowhere to count into.
    # Defaults True because the only rows that materialize through defaults are the ones the
    # client creates — every row the wizard seeds says so explicitly.
    is_added = Boolean(
        default=True,
        description="Added Row",
        hint="True for a row added during this count, as opposed to one the wizard opened with.",
    )
    current_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        readonly=True,
        description="On Hand",
    )
    counted_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Counted",
        hint="What you physically counted here.",
    )
    in_stock = Boolean(
        default=False,
        description="In Stock",
        hint="Tick when this serial is physically here.",
    )
    difference = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        readonly=True,
        description="Difference",
    )
    # Each row records its own adjustment move, so the reason belongs here and only here:
    # stock damaged in one bin and miscounted in another are two different findings. A
    # second, wizard-level Reason existed briefly and was removed — two inputs for one
    # concept in one modal read as a puzzle, not a convenience.
    reason = ManyToOne(
        "StockAdjustmentReason",
        related_name="adjust_quantity_wizard_lines",
        description="Reason",
        on_delete="SET NULL",
        hint="Why this row differs from the books.",
    )

    @Model.calculate("wizard")
    async def compute_tracking_flags(self):
        for record in self:
            wizard = record.wizard
            if not wizard:
                record.is_serial = False
                record.show_lot = False
                record.product = None
                continue
            await wizard.fetch_related("product", "product_variant")
            record.is_serial = bool(wizard.is_serial)
            record.show_lot = bool(wizard.show_lot)
            # The wizard's own `product` is read-through (`product_variant__product`), and
            # a parent rebuilt from the client's posted values may arrive without it
            # resolved — so fall back to the variant, which is always there.
            product = wizard.product
            if not product and wizard.product_variant:
                await wizard.product_variant.fetch_related("product")
                product = wizard.product_variant.product
            record.product = product

    async def counted_units(self, serial=False):
        """How many units this row says are here.

        For a serial the answer is the toggle and only the toggle — a serial is one
        physical unit, so "how many" is not a question worth asking, and reading a
        leftover number instead would let a cleared toggle apply as "no change". For
        everything else it is the counted quantity.
        """
        if serial:
            return 1.0 if self.in_stock else 0.0
        return self.counted_quantity

    @Model.ui_effect("in_stock")
    async def apply_serial_toggle(self):
        """Mirror the toggle into the quantity so the row reads consistently."""
        if self.is_serial:
            self.counted_quantity = 1.0 if self.in_stock else 0.0
            self._refresh_difference()

    @Model.ui_effect("counted_quantity")
    async def apply_counted_quantity(self):
        self._refresh_difference()

    @Model.ui_effect("location")
    async def apply_location(self):
        await self._resolve_key()

    @Model.ui_effect("lot")
    async def apply_lot(self):
        await self._resolve_key()

    async def _resolve_key(self):
        """A row the user adds learns what the books already say about the key it names.

        Two things follow from the key. Its lot decides whether the row counts a serial,
        so the grid can swap that row's counting cell for the toggle exactly as it does
        for rows that came from the books. And its on-hand is read from the books rather
        than assumed to be zero: adding a row for a location that already holds stock is
        a normal thing to do (the grid opened on a selection, or the quant sat at zero),
        and a row that showed "On Hand 0" against a location holding 5 would display a
        difference the confirm — which always re-reads the books — would not apply. That
        gap between what the grid shows and what Apply does is the whole reason this
        wizard was rebuilt.
        """
        await self.fetch_related("location", "lot")

        if self.lot and self.lot.lot_type == "Serial":
            self.is_serial = True

        if not self.is_existing:
            variant = await self._wizard_variant()
            if variant and self.location:
                StockLevel = get_model("StockLevel")
                self.current_quantity = await StockLevel.get_loose_quantity(
                    variant, self.location, self.lot
                )

        if self.is_serial:
            self.counted_quantity = 1.0 if self.in_stock else 0.0
        self._refresh_difference()

    async def _wizard_variant(self):
        """The product being counted, read off the parent the grid row carries."""
        await self.fetch_related("wizard")
        if not self.wizard:
            return None
        await self.wizard.fetch_related("product_variant")
        return self.wizard.product_variant

    def _refresh_difference(self):
        self.difference = (self.counted_quantity) - (self.current_quantity)
