# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.context import env_ctx
from datetime import datetime


class ScrapOrder(Model):
    _verbose_name = "Scrap Order"
    _collaborate = True
    _track = True
    _order_by = ["scrap_date DESC", "name DESC"]
    # Numbered from the scrap orders that exist, not a stored counter — see `_numbering`.
    # NO scope: `company` is `related_field="source_location__company"`, resolved after the
    # row lands, so it is not in the create vals for numbering to read — one series across
    # the install, as packages do. (The reference used to be computed from the row's id,
    # which does not exist yet when a record is created: every scrap order was "New".)
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "scrap_order_sequence",
            "date": None,
        },
    }

    # Once validated (Done) the scrap stock move has posted, so freeze backend edits.
    # Only `state` stays writable for workflow transitions; the transfer_move link and
    # scrap_date are written during the Draft → Done transition (still Draft in the DB,
    # so not yet frozen), never afterward, so they need no exclusion.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Done'])",
    }]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        index=True,
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="scrap_orders",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        filter="Q(track_inventory=True)",
    )
    product = ManyToOne(
        "Product",
        related_name="scrap_orders",
        description="Product",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
    )
    lot = ManyToOne(
        "Lot",
        related_name="scrap_orders",
        description="Lot/Serial",
        on_delete="RESTRICT",
        filter="Q(product__variants=product_variant)",
    )
    quantity = Float(
        default=1.0,
        precision="uom__rounding",
        suffix_field="uom",
        required=True,
        description="Quantity",
    )
    uom = ManyToOne(
        "UoM",
        related_name="scrap_orders",
        description="Unit of Measure",
        on_delete="RESTRICT",
        filter="Q(category=product_uom_category)",
        calculate="compute_uom",
        store=True,
        readonly=False,
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="scrap_orders_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    # The receipt, delivery or internal move the damaged goods were found on. It says where
    # they are (`compute_source_location`), limits the product to what it moves, and lets a
    # unit it holds reserved be scrapped at all (`_release_own_holds`).
    transfer = ManyToOne(
        "Transfer",
        related_name="scrap_orders",
        description="Transfer",
        on_delete="SET NULL",
        index=True,
        clone=False,
        hint="The transfer the damaged goods were found on.",
    )
    # Where the goods are, resolved from the document the scrap was raised on, on every path
    # — the form, the API, an import (`compute_source_location`). Always editable.
    source_location = ManyToOne(
        "Location",
        related_name="scrap_orders_from",
        required=True,
        description="Source Location",
        on_delete="RESTRICT",
        filter="Q(location_type='Storage')",
        calculate="compute_source_location",
        store=True,
        readonly=False,
    )
    scrap_location = ManyToOne(
        "Location",
        related_name="scrap_orders_to",
        required=True,
        description="Scrap Location",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_scrap_location(),
        hint="Destination location for scrapped products",
        filter="Q(is_scrap=True)",
    )
    reason = Selection(
        choices=["Damaged", "Expired", "Defective", "Obsolete", "Other"],
        default="Damaged",
        max_length=20,
        description="Reason",
    )
    state = Selection(
        choices=["Draft", "Done"],
        default="Draft",
        max_length=20,
        description="Status",
    )
    scrap_date = Datetime(
        description="Scrap Date",
        hint="Date when the scrap was processed",
    )

    # Link to transfer move for cost tracking (cost accessed via transfer_move → CostLayers)
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="scrap_orders",
        description="Transfer Move",
        on_delete="SET NULL",
    )

    # Company scoping — derived from the location where the scrap physically happens, the
    # same pattern every other inventory document uses (Transfer/Package/StockLedger derive
    # company from their location/warehouse). A scrap belongs to its source location's
    # company, never the acting user's — scrapping stock in another company's location must
    # not produce a document stamped to the user's company (the same-company reference check
    # would reject its own product/location refs). Deriving it makes divergence impossible.
    company = ManyToOne(
        "Company",
        related_name="scrap_orders",
        description="Company",
        related_field="source_location__company",
        on_delete="CASCADE",
    )
    currency = ManyToOne(
        "Currency",
        related_name="scrap_orders",
        description="Currency",
        default=lambda self: self.get_default_currency(),
        on_delete="RESTRICT",
    )

    # Computed cost from transfer move
    total_cost = Monetary(
        description="Total Cost",
        currency_field="currency",
        calculate="compute_total_cost",
        store=False,
        hint="Total cost of scrapped items",
    )

    async def get_default_currency(self):
        """Get currency from company."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    # `company` and `currency` are read below (the conversion); undeclared, a list never
    # fetched them and the Scrap Orders screen failed as soon as a scrapped order existed.
    @Model.calculate("transfer_move", "quantity", "product_variant", "company", "currency")
    async def compute_total_cost(self):
        """Get total cost from the transfer move (post-validate) or product cost price (draft)."""
        for record in self:
            if record.transfer_move:
                # The move values itself in its own currency and the scrap order in its own;
                # both are defaulted independently, so the figure converts rather than being
                # copied across.
                await record.fetch_related("transfer_move__currency", "currency")
                record.total_cost = await amount_in(
                    record.transfer_move.total_cost,
                    record.transfer_move.currency,
                    record.currency,
                    company_id=record.company_id,
                )
            else:
                # Pre-validate: estimate from product cost price
                qty = record.quantity
                unit_cost = 0
                if record.product_variant:
                    await record.product_variant.fetch_related("product")
                    product = record.product_variant.product
                    if product:
                        unit_cost = product.cost_price
                record.total_cost = qty * unit_cost

    async def get_default_location(self):
        """Get the default location (stock location of default warehouse)."""
        env = env_ctx.get()
        company = await get_user_company(self)
        if company:
            warehouse = await get_model("Warehouse").main_for_company(company.id)
            if warehouse:
                await warehouse.fetch_related("location_stock")
                return warehouse.location_stock
        return None

    async def get_default_scrap_location(self):
        """The scrap location for THIS SCRAP'S COMPANY — the company of the location the goods
        leave from (see `Location.scrap_location_for`)."""
        company = None
        if self.source_location_id:
            await self.fetch_related("source_location", "source_location__company")
            if self.source_location:
                company = self.source_location.company
        return await get_model("Location").scrap_location_for(company)

    @Model.calculate("transfer", "product_variant")
    async def compute_source_location(self):
        """Where the goods to scrap are. Raised on a transfer: where that transfer has this
        product (`Transfer.goods_location`) — taken from, until it is done; put, after.
        Otherwise a location already set stands, and an unset one is the main warehouse's
        stock."""
        await self.fetch_related("transfer")
        default = None
        for scrap in self:
            location = None
            if scrap.transfer:
                location = await scrap.transfer.goods_location(scrap.product_variant_id)
            if not location:
                location = scrap.source_location
            if not location:
                if default is None:
                    default = await scrap.get_default_location() or False
                location = default or None
            scrap.source_location = location

    @Model.validate("transfer", "product_variant")
    async def validate_belongs_to_transfer(self):
        """A scrap raised on a transfer is of something that transfer moves. The product
        picker offers only those; this holds on every other path."""
        if not self.transfer_id or not self.product_variant_id or self.state == "Done":
            return
        await self.fetch_related("transfer")
        if self.product_variant_id not in await self.transfer.product_variant_ids():
            raise UserError(
                t(
                    "{transfer} does not move this product. Choose one of the products on it.",
                    transfer=self.transfer.name,
                )
            )

    async def holding_transfer_ids(self):
        """The transfers whose reservations this scrap may take its stock from — the
        documents it was raised against. A unit damaged while one of them holds it is THAT
        document's unit, so its hold gives way rather than refusing the scrap
        (`_release_own_holds`). Any other document's hold still stands."""
        return [self.transfer_id] if self.transfer_id else []

    async def _release_own_holds(self, quantity):
        """Make room for scrapping `quantity` (the variant's UoM) out of stock that the
        scrap's own documents hold reserved.

        Stock reserved for a document cannot be taken by another (`StockLevel`'s reserved
        floor), and a scrap is another document — so a delivery holding its only units
        could never scrap the one that broke. Only what the free stock beside it cannot
        cover is let go, newest hold first, each line keeping what still stands
        (`TransferLine.give_up_held`). Returns the transfers whose holds shrank, for
        `Transfer.recover_reservation` once the scrap has moved the stock."""
        transfer_ids = await self.holding_transfer_ids()
        if not transfer_ids:
            return []
        StockReservation = get_model("StockReservation")
        lot_q = Q(lot=self.lot_id) if self.lot_id else Q(lot__isnull=True)
        holds = (
            await StockReservation.filter(
                Q(origin_model="Transfer")
                & Q(origin_id__in=transfer_ids)
                & Q(product_variant=self.product_variant_id)
                & Q(location=self.source_location_id)
                & lot_q
                & Q(state__in=["Reserved", "Partially Consumed"])
                # The scrap takes the loose row (`get_loose_quantity`); holds on consignment
                # or packaged stock sit on rows it never touches.
                & Q(stock_level__owner__isnull=True)
                & Q(stock_level__package__isnull=True)
            )
            .prefetch_related("stock_level")
            .order_by("id DESC")
            .all()
        )
        if not holds:
            return []
        level = holds[0].stock_level
        reserved = await StockReservation.get_reserved_quantity_for_stock_level(level)
        short = quantity - max(level.quantity - reserved, 0.0)
        if short <= 1e-9:
            return []
        lines = await get_model("TransferLine").filter(reservation__in=[h.id for h in holds]).all()
        by_hold = {line.reservation_id: line for line in lines}
        touched = []
        for hold in holds:
            if short <= 1e-9:
                break
            line = by_hold.get(hold.id)
            if not line:
                continue
            short -= await line.give_up_held(short)
            if line.transfer_id not in touched:
                touched.append(line.transfer_id)
        return touched

    @Model.calculate("product_variant")
    async def compute_uom(self):
        """The product's own unit, on every path — the form, an API call, an import, another
        module. Left blank, the scrap's quantity has no unit on screen or on the printed
        record. The caller's unit stands once given (an editable compute); a change of
        product derives it again."""
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom"
        )
        for scrap in self:
            variant = scrap.product_variant
            product = variant.product if variant else None
            scrap.uom = product.uom if product else None

    @Model.validate("quantity")
    async def validate_quantity(self):
        if self.quantity <= 0:
            raise UserError("Quantity must be greater than zero.")

    @Model.validate("lot", "product_variant")
    async def validate_lot_tracking(self):
        """Validate lot requirements based on product tracking."""
        # Don't enforce lot requirement on draft orders — users can add the lot
        # before validating. The check is enforced in TransferMove.record() during
        # action_validate().
        if not self.state or self.state == "Draft":
            return

        if not self.product_variant:
            return

        await self.fetch_related("product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product

        if product and product.tracking in ["Lot", "Serial"]:
            if not self.lot:
                raise UserError(
                    t(
                        "Product '{product}' requires lot/serial tracking. Please specify a lot or serial number.",
                        product=product.name,
                    )
                )

        if product and product.tracking == "Serial" and self.quantity != 1:
            raise UserError(
                t("Product '{product}' uses serial number tracking. Quantity must be 1.", product=product.name)
            )

    @Model.validate("uom", "product_variant")
    async def validate_uom_category(self):
        """Ensure selected UoM is compatible with product's UoM (same category)."""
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

        # Check if UoMs are compatible (same category)
        if not await self.uom.is_compatible(product_uom):
            await self.uom.fetch_related("category")
            await product_uom.fetch_related("category")
            uom_cat = self.uom.category.name if self.uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                t(
                    "UoM '{uom}' ({uom_cat}) is not compatible with "
                    "product UoM '{product_uom}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    uom=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom=product_uom.name,
                    product_cat=product_cat,
                )
            )

    async def get_qty_in_product_uom(self, qty: float = None) -> float:
        """Convert a quantity from scrap order's UoM to product's base UoM.

        Args:
            qty: Quantity to convert (defaults to self.quantity)

        Returns:
            Quantity in product's base UoM
        """
        if qty is None:
            qty = self.quantity

        if qty == 0:
            return 0

        await self.fetch_related("uom", "product_variant")
        if not self.uom or not self.product_variant:
            return qty

        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            return qty

        await product.fetch_related("uom")
        product_uom = product.uom
        if not product_uom:
            return qty

        # Same UoM - no conversion needed
        if self.uom.id == product_uom.id:
            return qty

        # Convert from scrap order UoM to product UoM
        return await self.uom.convert(qty, product_uom)

    async def action_validate(self):
        """Validate the scrap order and create a transfer move.

        This method is atomic - it locks the stock level before checking availability
        and updating, preventing race conditions with concurrent operations.

        Quantities are converted from the scrap order's UoM to the product's
        base UoM before checking availability and updating stock levels.
        """
        if self.state != "Draft":
            raise UserError("Only draft scrap orders can be validated.")

        env = env_ctx.get()
        StockLevel = get_model("StockLevel")

        await self.fetch_related("product_variant", "lot", "source_location", "scrap_location", "uom")

        # Convert quantity from scrap order's UoM to product's base UoM
        # Stock levels store quantities in base UoM
        qty_in_base_uom = await self.get_qty_in_product_uom()

        # Measure the loose row the scrap will actually decrement. A bare `lot=None`
        # filter matched ANY lot, so an untracked product's availability could be read
        # off a lotted/consignment row instead of its own.
        available = await StockLevel.get_loose_quantity(
            self.product_variant, self.source_location, self.lot
        )

        if available < qty_in_base_uom:
            # Get product UoM for error message
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product
            await product.fetch_related("uom")
            product_uom_name = product.uom.name if product.uom else "units"
            raise UserError(
                t(
                    "Insufficient quantity. Available: {available} {uom}, "
                    "Required: {required} {required_uom}",
                    available=available,
                    uom=product_uom_name,
                    required=qty_in_base_uom,
                    required_uom=product_uom_name,
                )
            )

        # Check for expired lots - warn if scrapping non-expired while expired exists
        if self.lot:
            await self._check_lot_expiration()

        # A unit the scrap's own transfer holds reserved is let go by that transfer first.
        released_from = await self._release_own_holds(qty_in_base_uom)

        # Record the scrap move (creates TransferMove, updates StockLevels, CostLayer, StockLedger)
        TransferMove = get_model("TransferMove")
        move = await TransferMove.record(
            product_variant=self.product_variant,
            quantity=qty_in_base_uom,
            source_location=self.source_location,
            dest_location=self.scrap_location,
            move_type="Scrap",
            lot=self.lot,
            origin=self.name,
            allow_negative=False,  # Scrap should not create negative stock
        )
        self.transfer_move = move

        self.state = "Done"
        self.scrap_date = utc_now()
        await self.save()

        # Only now, with the damaged units gone, may a transfer that let go of them look for
        # replacements — before, it would have reserved the very units being scrapped.
        if released_from:
            Transfer = get_model("Transfer")
            for transfer in await Transfer.filter(id__in=released_from).all():
                await transfer.recover_reservation()

    async def _check_lot_expiration(self):
        """Check if there are expired lots that should be scrapped first."""
        env = env_ctx.get()
        Lot = get_model("Lot")

        await self.fetch_related("lot")
        current_lot = self.lot

        # If current lot is not expired, check if expired lots exist
        if current_lot and current_lot.expiration_date:
            today = await company_today(self.company_id)  # expired on the scrapping company's day
            if current_lot.expiration_date >= today:
                # Current lot is not expired - check for expired alternatives
                expired_lots = await Lot.filter(
                    product=current_lot.product,
                    expiration_date__lt=today,
                ).all()

                if expired_lots:
                    # Check if any expired lot has stock at this location
                    StockLevel = get_model("StockLevel")
                    for expired_lot in expired_lots:
                        stock_level = await StockLevel.filter(
                            product_variant=self.product_variant,
                            location=self.source_location,
                            lot=expired_lot,
                            quantity__gt=0,
                        ).first()
                        if stock_level:
                            raise UserError(
                                t_plural(
                                    "Lot '{lot}' is expired and has {quantity} unit "
                                    "at this location. Consider scrapping expired stock first.",
                                    "Lot '{lot}' is expired and has {quantity} units "
                                    "at this location. Consider scrapping expired stock first.",
                                    count=stock_level.quantity,
                                    lot=expired_lot.name,
                                    quantity=stock_level.quantity,
                                )
                            )

    async def action_view_transfer_move(self):
        """Navigate to the transfer move record."""
        if not self.transfer_move:
            raise UserError("No transfer move linked.")
        await self.fetch_related("transfer_move")
        return await get_action(
            model="TransferMove",
            record_id=self.transfer_move.id,
        )
