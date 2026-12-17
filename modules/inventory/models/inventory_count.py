# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, timedelta
from math import ceil

from fullfinity.engine.action_builder import get_action
from fullfinity.engine.tree import child_of


class InventoryCount(Model):
    _verbose_name = "Inventory Count"
    _collaborate = True
    _track = True
    _order_by = ["scheduled_date DESC", "name DESC"]
    _controlled_edits = [{
        "exclusions": ["state", "lines", "start_date", "end_date"],
        "condition": "Q(state__neq='Draft')",
    }]

    company = ManyToOne(
        "Company",
        related_name="inventory_counts",
        description="Company",
        on_delete="SET NULL",
        related_field="location__warehouse__company",
    )
    # Derived, not defaulted. A count belongs to the company that owns the location being
    # counted — the same rule StockLevel, StockLedger and StockReservation already use.
    # Defaulting to the creating user's company let a user whose default is company A start
    # a count in company B's warehouse and have it belong to A, so the count sheet and the
    # stock it adjusts disagreed about whose inventory it was.
    name = Char(
        max_length=100,
        description="Reference",
        required=True,
        hint="A descriptive name for this count (e.g. 'Q3 Warehouse A Cycle Count').",
    )
    count_type = Selection(
        choices=["Full", "Partial", "Cycle"],
        default="Partial",
        max_length=20,
        description="Count Type",
        hint="Full: the location and every bin in it.\nPartial: specific products.\n"
        "Cycle: the bins due for counting today, counted blind — the counter does not see "
        "the expected quantity.",
    )
    state = Selection(
        choices=["Draft", "In Progress", "Done", "Cancelled"],
        default="Draft",
        max_length=30,
        description="Status",
    )
    freeze_stock = Boolean(
        default=False,
        description="Freeze Stock",
        hint="Prevent transfers from using this location while count is active.",
    )
    location = ManyToOne(
        "Location",
        related_name="inventory_counts",
        required=True,
        description="Location",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_location(),
        filter="Q(location_type='Storage')",
    )

    # Which bins, when not the whole location. Start Today's Count fills it with the bins
    # due; each is counted WHOLE, every product in it, so an item put away in the wrong bin
    # turns up where a product-by-product list would never look for it.
    bins = ManyToMany(
        "Location",
        through="FkInventoryCountBin",
        related_name="inventory_counts_binned",
        description="Bins",
        hint="Count only these bins, each in full. Leave empty to count the whole location.",
        filter="Q(location_type='Storage')",
    )

    # Filters
    product_filter = Selection(
        choices=["All", "Specific Categories", "Specific Products"],
        default="All",
        max_length=20,
        description="Product Filter",
    )
    count_by_lot = Boolean(
        default=False,
        description="Count by Lot",
        hint="Split count lines per lot/serial.",
    )
    count_by_owner = Boolean(
        default=False,
        description="Count by Owner",
        hint="Split count lines per owner for consignment stock.",
    )
    count_by_package = Boolean(
        default=False,
        description="Count by Package",
        hint="Split count lines per package.",
    )
    include_zero_stock = Boolean(
        default=True,
        description="Include Zero Stock",
        hint="Include products with no current stock at this location.",
    )
    default_current_stock = Boolean(
        default=False,
        description="Default to Current Stock",
        hint="Pre-fill each line's counted quantity with the current on-hand "
        "quantity at this location instead of zero.",
    )
    categories = ManyToMany(
        "ProductCategory",
        through="FkInventoryCountCategory",
        related_name="inventory_counts",
        description="Specific Categories",
        hint="Only count products in these categories.",
    )
    products = ManyToMany(
        "Product",
        through="FkInventoryCountProduct",
        related_name="inventory_counts",
        description="Specific Products",
        hint="Only count these products.",
        filter="Q(track_inventory=True) & (Q(company=company) | Q(company__isnull=True))",
    )

    # Dates
    scheduled_date = Date(
        description="Scheduled Date",
        required=True,
        default=lambda self: company_today(),
    )
    start_date = Datetime(description="Start Date")
    end_date = Datetime(description="End Date")

    # Assignment
    assigned_to = ManyToOne(
        "User",
        related_name="assigned_inventory_counts",
        description="Assigned To",
        on_delete="RESTRICT",
        required=True,
        default=lambda self: get_current_user(self),
        filter="Q(groups__identifier='core_internal')",
    )

    # Lines
    lines = OneToMany(
        related_model="InventoryCountLine",
        related_name="inventory_count",
        description="Count Lines",
    )

    # Computed
    is_blind = Boolean(
        description="Blind Count",
        calculate="compute_is_blind",
        store=False,
        hint="The counter does not see the expected quantity until the count is done.",
    )
    line_count = Integer(
        default=0,
        calculate="compute_line_count",
        store=False,
        description="Lines",
    )
    discrepancy_count = Integer(
        default=0,
        calculate="compute_discrepancy_count",
        store=False,
        description="Discrepancies",
    )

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

    @Model.calculate("count_type", "state")
    async def compute_is_blind(self):
        for record in self:
            record.is_blind = record.count_type == "Cycle" and record.state != "Done"

    async def compute_line_count(self):
        """Count total lines using database aggregation."""
        env = env_ctx.get()
        InventoryCountLine = get_model("InventoryCountLine")
        for record in self:
            record.line_count = await InventoryCountLine.filter(inventory_count=record).count()

    async def compute_discrepancy_count(self):
        """Count lines with discrepancies.

        Fetches lines and counts those where counted differs from expected.
        Since difference is a computed field, we need to evaluate it.
        """
        env = env_ctx.get()
        InventoryCountLine = get_model("InventoryCountLine")
        for record in self:
            lines = await InventoryCountLine.filter(inventory_count=record).all()
            record.discrepancy_count = sum(
                1 for line in lines if abs(line.counted_qty - line.expected_qty) > 0.001
            )

    async def action_start(self):
        """Start the inventory count."""
        if self.state != "Draft":
            raise UserError("Only draft inventory counts can be started.")

        # Populate lines based on filter
        await self._populate_lines()

        self.state = "In Progress"
        self.start_date = utc_now()
        await self.save()

    async def is_location_frozen(cls, location):
        """Check if a location is frozen by an active count."""
        if not location:
            return False
        return location.id in await cls.frozen_location_ids([location.id])

    async def frozen_location_ids(cls, location_ids):
        """The ids among `location_ids` that an active count has frozen.

        A count freezes its location and every bin under it — it counts all of them, so a
        transfer into any of them would move stock the count is reading.
        """
        wanted = {location_id for location_id in location_ids if location_id}
        if not wanted:
            return set()
        counts = await cls.filter(freeze_stock=True, state="In Progress").prefetch_related("location").all()
        roots = [count.location.parent_path for count in counts if count.location and count.location.parent_path]
        if not roots:
            return set()
        locations = await get_model("Location").filter(id__in=sorted(wanted)).values("id", "parent_path").all()
        return {
            row["id"] for row in locations
            if row["parent_path"] and any(row["parent_path"].startswith(root) for root in roots)
        }

    async def _bins_counted(self):
        """The storage locations this count covers: its chosen bins, else its location and
        every storage location under it."""
        Location = get_model("Location")
        await self.fetch_related("location", "bins")
        if self.bins:
            return list(self.bins)
        with elevate():
            return await Location.filter(
                await child_of(Location, self.location), location_type="Storage",
            ).all()

    async def _populate_lines(self):
        """Populate count lines from current stock and optionally all products.

        Behavior depends on settings:
        - include_zero_stock=True: Include all matching products, even those with 0 stock
        - include_zero_stock=False: Only include products that have existing stock levels
        - product_filter: Filters which products are included
          (All / Specific Categories / Specific Products)
        - count_by_lot/owner/package: Split lines by these dimensions

        Always excludes archived products (active=False).
        """
        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        InventoryCountLine = get_model("InventoryCountLine")

        # Fetch location and company for filter
        await self.fetch_related("location", "company")
        location = self.location
        if not location:
            location = await self.get_default_location()

        if not location:
            return
        bins = await self._bins_counted()
        if not bins:
            return

        # Build product filter - always exclude archived products and only track_inventory
        # Also filter by company: products with no company (global) or matching company
        company_filter = Q(company__isnull=True)
        if self.company:
            company_filter = company_filter | Q(company=self.company)

        # Kits are excluded on their own merits: a bundle has no physical unit to count —
        # the components on the shelf are what exists, and they are counted in their own
        # right. `is_kit` is a stored column, so this stays a single query.
        product_filter = {"active": True, "track_inventory": True, "is_kit": False}

        if self.product_filter == "Specific Categories":
            await self.fetch_related("categories")
            category_ids = [c.id for c in (self.categories or [])]
            if category_ids:
                product_filter["category__id__in"] = category_ids
            else:
                return
        elif self.product_filter == "Specific Products":
            await self.fetch_related("products")
            specific_ids = [p.id for p in (self.products or [])]
            if specific_ids:
                product_filter["id__in"] = specific_ids
            else:
                return

        # Get filtered products using ORM
        with elevate():
            products = await Product.filter(company_filter, **product_filter).prefetch_related("uom").all()

        product_map = {p.id: p for p in products}

        if not product_map:
            return

        # Get all variants for these products (also exclude archived variants)
        variant_filter = {"product__id__in": list(product_map.keys()), "active": True}
        with elevate():
            variants = await ProductVariant.filter(**variant_filter).prefetch_related("product").all()

        # Build variant_map with product_id for lookup
        variant_map = {}
        variant_product_map = {}  # variant_id -> product_id
        for v in variants:
            variant_map[v.id] = v
            variant_product_map[v.id] = v.product.id if v.product else None

        if not variant_map:
            return

        # Get stock levels at this location for matching variants.
        #
        # Scoped to the count's own company, like the Product read above. StockLevel carries
        # a company, and this read is elevated — which lifts ACLs but not the company filter,
        # and lifts nothing at all when there is no user (a scheduled count). Unscoped, stock
        # belonging to another company could become a line on this company's count sheet and
        # be adjusted by it.
        with elevate():
            stock_levels = (
                await StockLevel.filter(
                    company_filter,
                    location__in=[b.id for b in bins],
                    product_variant__id__in=list(variant_map.keys()),
                )
                .prefetch_related("product_variant", "location", "lot", "owner", "package")
                .all()
            )

        # Build line_map from stock levels (products with stock)
        line_map = {}

        for stock_level in stock_levels:
            if not stock_level.product_variant:
                continue

            variant_id = stock_level.product_variant.id
            variant = variant_map.get(variant_id)
            if not variant:
                continue

            product_id = variant_product_map.get(variant_id)
            product = product_map.get(product_id)
            if not product:
                continue

            lot, owner, package = self._line_split(stock_level, product)
            key = self._line_key(stock_level.location_id, variant_id, lot, owner, package)

            entry = line_map.get(key)
            if not entry:
                line_map[key] = {
                    "location": stock_level.location,
                    "product_variant": variant,
                    "lot": lot,
                    "owner": owner,
                    "package": package,
                    "expected_qty": stock_level.quantity,
                    "uom": product.uom,
                }
            else:
                entry["expected_qty"] += stock_level.quantity

        # If include_zero_stock, add variants that have no stock levels at this location
        if self.include_zero_stock:
            # Find variants that already have an entry in line_map
            variants_with_stock = {key[1] for key in line_map.keys()}

            for variant_id, variant in variant_map.items():
                if variant_id in variants_with_stock:
                    continue  # Already has a line from stock levels

                product_id = variant_product_map.get(variant_id)
                product = product_map.get(product_id)
                if not product:
                    continue

                # Add entry with 0 expected qty, on the count's own location: a product
                # with no stock anywhere here has no bin of its own to be listed under.
                key = self._line_key(location.id, variant_id, None, None, None)
                line_map[key] = {
                    "location": location,
                    "product_variant": variant,
                    "lot": None,
                    "owner": None,
                    "package": None,
                    "expected_qty": 0,
                    "uom": product.uom,
                }

        # A row someone asked to have counted — a short pick, a bin a pick emptied — is on
        # the sheet even when nothing is left in the bin: confirming it is empty IS the count.
        requests = await self._open_requests([b.id for b in bins], list(variant_map))
        for (bin_id, variant_id), reason in requests.items():
            if not any(k[0] == bin_id and k[1] == variant_id for k in line_map):
                bin_record = next(b for b in bins if b.id == bin_id)
                product = product_map.get(variant_product_map.get(variant_id))
                line_map[self._line_key(bin_id, variant_id, None, None, None)] = {
                    "location": bin_record, "product_variant": variant_map[variant_id],
                    "lot": None, "owner": None, "package": None,
                    "expected_qty": 0, "uom": product.uom,
                }

        # Create lines. When "Default to Current Stock" is on, seed the counted
        # quantity with the expected (current on-hand) quantity so the counter
        # only edits the rows that differ; otherwise start at zero. A blind count never
        # pre-fills: seeing the system's figure is exactly what it exists to avoid.
        prefill = self.default_current_stock and self.count_type != "Cycle"
        # Stocked lines in bin order, so the sheet walks the shelves; lines with nothing on
        # hand (zero-stock products, rows flagged empty) follow, in the order they were found.
        stocked = sorted(((k, e) for k, e in line_map.items() if e["expected_qty"]), key=lambda item: item[0])
        rest = [(k, e) for k, e in line_map.items() if not e["expected_qty"]]
        for key, entry in stocked + rest:
            expected = entry["expected_qty"]
            await InventoryCountLine.create(
                inventory_count=self,
                location=entry["location"],
                request_reason=requests.get((key[0], key[1])),
                product_variant=entry["product_variant"],
                lot=entry["lot"],
                owner=entry["owner"],
                package=entry["package"],
                uom=entry["uom"],
                expected_qty=expected,
                counted_qty=expected if prefill else 0,
            )

    def _line_split(self, stock_level, product):
        """Which of a stock level's lot / owner / package this count keeps apart.

        The one answer both to how lines are built (`_populate_lines`) and to which stock a
        line is compared with later (`_current_quantities`) — they must group stock alike, or
        a line would be compared with a different pile of stock than the one it lists.
        """
        # Lot/serial-tracked products are always counted per-lot regardless of
        # count_by_lot: a tracked product's stock lives on per-lot levels, and
        # any adjustment it produces must name a lot to be reservable.
        count_by_lot = self.count_by_lot or product.tracking in ["Lot", "Serial"]
        lot = stock_level.lot if count_by_lot else None
        owner = stock_level.owner if self.count_by_owner else None
        package = stock_level.package if self.count_by_package else None
        return lot, owner, package

    def _line_key(self, location_id, variant_id, lot, owner, package):
        return (
            location_id,
            variant_id,
            lot.id if lot else 0,
            owner.id if owner else 0,
            package.id if package else 0,
        )

    async def _current_quantities(self, lines):
        """On-hand quantity now, in the product's unit, for each of this count's `lines`.

        Returns `{line.id: quantity}` — one stock query for all of them. A line whose
        product has no stock here (a zero-stock line, an item found that the system did not
        expect) reads 0.
        """
        if not lines:
            return {}
        StockLevel = get_model("StockLevel")
        await self.fetch_related("company")
        variant_ids = sorted({line.product_variant_id for line in lines})
        location_ids = sorted({line.location_id for line in lines})
        company_filter = Q(company__isnull=True)
        if self.company:
            company_filter = company_filter | Q(company=self.company)
        # Elevated and company-scoped for the reason `_populate_lines` gives.
        with elevate():
            stock_levels = (
                await StockLevel.filter(
                    company_filter,
                    location__in=location_ids,
                    product_variant__id__in=variant_ids,
                )
                .prefetch_related("product_variant__product", "lot", "owner", "package")
                .all()
            )
        on_hand = {}
        for stock_level in stock_levels:
            lot, owner, package = self._line_split(stock_level, stock_level.product_variant.product)
            key = self._line_key(stock_level.location_id, stock_level.product_variant_id, lot, owner, package)
            on_hand[key] = on_hand.get(key, 0) + stock_level.quantity
        result = {}
        for line in lines:
            await line.fetch_related("lot", "owner", "package")
            key = self._line_key(line.location_id, line.product_variant_id, line.lot, line.owner, line.package)
            result[line.id] = on_hand.get(key, 0)
        return result

    async def action_validate(self):
        """Validate the count and apply adjustments."""
        if self.state != "In Progress":
            raise UserError("Only in-progress counts can be validated.")

        await self.fetch_related("lines", "location")

        if not self.lines:
            raise UserError("No lines to validate.")

        await self._settle_uncounted_lines()

        if self.count_type == "Cycle":
            outcome = await self._ask_for_recounts()
            if outcome:
                return outcome

        await self._record_results()

        # Create adjustment moves for discrepancies
        await self._create_adjustment_moves()

        self.state = "Done"
        self.end_date = utc_now()
        await self.save()
        await self._close_requests()

    async def _settle_uncounted_lines(self):
        """Compare every line nobody counted with stock as it stands at validation.

        A counted line already carries the stock figure from the moment it was counted
        (`InventoryCountLine.update`). One left untouched is given its answer now: zero
        found, or — when the sheet was pre-filled with current stock — the system figure
        confirmed, which posts no adjustment whatever moved since the count started.
        """
        uncounted = [line for line in self.lines if not line.counted_at]
        if not uncounted:
            return
        current = await self._current_quantities(uncounted)
        now = utc_now()
        # Elevated: the expected figure is the count's own derived value, frozen to
        # users once the count is under way (only `counted_qty` is excluded).
        with elevate():
            for line in uncounted:
                vals = {"expected_qty": current[line.id], "counted_at": now}
                if self.default_current_stock:
                    vals["counted_qty"] = current[line.id]
                await line.update(**vals)

    async def _ask_for_recounts(self):
        """On a blind count, send every line that disagrees with stock back for a second count.

        The counter never saw the expected figure, so a mismatch is either a real stock error
        or a miscount — and a second look tells them apart for the price of a minute. The
        first number is kept beside the line; whatever the second count says stands, match
        or not. Returns the message to show while any line is waiting, else None.
        """
        waiting = [line for line in self.lines if line.needs_recount]
        fresh = [
            line for line in self.lines
            if not line.needs_recount and line.first_count is None
            and abs(line.counted_qty - line.expected_qty) > 1e-9
        ]
        if fresh:
            # Elevated: the recount marks are the count's own bookkeeping on a sheet that is
            # frozen to users except for the counted quantity.
            with elevate():
                for line in fresh:
                    await line.update(first_count=line.counted_qty, needs_recount=True)
            waiting.extend(fresh)
        if not waiting:
            return None
        return {
            "type": "notify",
            "color": "orange",
            "title": t("Count these again"),
            "message": t_plural(
                "{count} line doesn't match the system. Count it again — whatever the second "
                "count says stands — then validate.",
                "{count} lines don't match the system. Count them again — whatever the second "
                "count says stands — then validate.",
                count=len(waiting),
            ),
        }

    async def _record_results(self):
        """Stamp each line with whether the system was right and the product's counting
        group at the time, so count accuracy reads straight off the lines that were counted."""
        products = {}
        for line in self.lines:
            await line.fetch_related("product_variant__product")
            products[line.id] = line.product_variant.product
        with elevate():
            for line in self.lines:
                product = products[line.id]
                matched = abs((line.first_count if line.first_count is not None else line.counted_qty)
                              - line.expected_qty) < 1e-9
                await line.update(matched=matched, count_group=product.count_group)

    async def _open_requests(cls, bin_ids, variant_ids=None):
        """{(bin id, variant id): reason} for the rows asked to be counted in these bins —
        a short pick, a bin a pick emptied, or stock that went negative."""
        CountRequest = get_model("CountRequest")
        StockLevel = get_model("StockLevel")
        if not bin_ids:
            return {}
        reasons = {}
        filters = {"location__in": bin_ids}
        if variant_ids is not None:
            filters["product_variant__in"] = variant_ids
        with elevate():
            for row in await CountRequest.filter(**filters).order_by("id ASC").values(
                "location", "product_variant", "reason",
            ).all():
                reasons[(row["location"], row["product_variant"])] = row["reason"]
            negative = await StockLevel.filter(quantity__lt=0, **filters).values(
                "location", "product_variant",
            ).all()
        for row in negative:
            reasons[(row["location"], row["product_variant"])] = "Negative Stock"
        return reasons

    async def _close_requests(self):
        """A validated count answers every request for a row it counted that was raised
        before the line was counted."""
        CountRequest = get_model("CountRequest")
        with elevate():
            for line in self.lines:
                await CountRequest.filter(
                    location=line.location_id,
                    product_variant=line.product_variant_id,
                    created_date__lte=line.counted_at or self.end_date,
                ).delete()

    # ------------------------------------------------------------------------------
    # Cycle counting
    # ------------------------------------------------------------------------------

    async def cycle_count_intervals(cls):
        """Days between counts for each counting group, as configured."""
        Configuration = get_model("Configuration")
        return {
            "Top": await Configuration.get_config("inventory_count_days_top"),
            "Regular": await Configuration.get_config("inventory_count_days_regular"),
            "Slow": await Configuration.get_config("inventory_count_days_slow"),
        }

    async def cycle_count_plan(cls, warehouse, today=None):
        """Which bins of `warehouse` to count today, most urgent first.

        Every row (product in a bin) is due its group's interval after it was last counted —
        or, never counted, the Top interval after it arrived, so new stock is checked early.
        The day's quota is the number of rows that keeps every row inside its interval
        (Σ 1/interval), so the work is spread evenly instead of piling up on due dates.
        Rows asked for — a short pick, a bin a pick emptied, negative stock — come first
        and are always in. Bins are taken whole, in order, until the quota is covered.

        Returns `{"bins": [location ids], "rows_due": n, "quota": n}`; bins already on an
        open count are left out, so pressing the button twice never counts a bin twice.
        """
        Location = get_model("Location")
        StockLevel = get_model("StockLevel")
        InventoryCountLine = get_model("InventoryCountLine")
        today = today or await company_today(warehouse.company_id)
        await warehouse.fetch_related("location_stock")
        if not warehouse.location_stock:
            return {"bins": [], "rows_due": 0, "quota": 0}
        with elevate():
            bins = await Location.filter(
                await child_of(Location, warehouse.location_stock), location_type="Storage",
            ).values("id", "complete_name").all()
            bin_ids = [b["id"] for b in bins]
            busy = await get_model("FkInventoryCountBin").filter(
                inventory_count__state__in=["Draft", "In Progress"],
                inventory_count__count_type="Cycle",
                location__in=bin_ids,
            ).values("location").all()
            busy_bins = {row["location"] for row in busy}
            stock = await StockLevel.filter(location__in=bin_ids, quantity__neq=0).values(
                "location", "product_variant", "created_date",
            ).all()
            product_of = {
                row["id"]: row["product"]
                for row in await get_model("ProductVariant").filter(
                    id__in=list({r["product_variant"] for r in stock}) or [0],
                ).include_archived().values("id", "product").all()
            }
            last = await InventoryCountLine.filter(
                inventory_count__state="Done", location__in=bin_ids,
            ).order_by().annotate(last=Max("counted_at")).group_by(
                "location__id", "product_variant__id",
            ).all()
        last_counted = {(r["location__id"], r["product_variant__id"]): r["last"] for r in last}
        rows = {}
        for r in stock:
            key = (r["location"], r["product_variant"])
            first = r["created_date"]
            if key not in rows or (first and first < rows[key]["since"]):
                rows[key] = {"since": first, "product": product_of.get(r["product_variant"])}
        if not rows:
            return {"bins": [], "rows_due": 0, "quota": 0}

        Product = get_model("Product")
        groups = {
            p["id"]: p["count_group"]
            for p in await Product.filter(id__in=list({r["product"] for r in rows.values()})).values(
                "id", "count_group",
            ).all()
        }
        intervals = await cls.cycle_count_intervals()
        requested = await cls._open_requests(bin_ids)

        def due_date(key, row):
            interval = intervals[groups.get(row["product"], "Slow")]
            counted = last_counted.get(key)
            if counted:
                return counted.date() + timedelta(days=interval)
            since = row["since"].date() if row["since"] else today
            return since + timedelta(days=min(interval, intervals["Top"]))

        quota = ceil(sum(1 / max(intervals[groups.get(row["product"], "Slow")], 1) for row in rows.values()))
        rows_due = sum(1 for key, row in rows.items() if due_date(key, row) <= today)
        rows_per_bin = {}
        for key in rows:
            rows_per_bin[key[0]] = rows_per_bin.get(key[0], 0) + 1

        chosen, covered = [], 0
        for bin_id in sorted({key[0] for key in requested}):
            if bin_id not in busy_bins and bin_id not in chosen:
                chosen.append(bin_id)
                covered += rows_per_bin.get(bin_id, 1)
        for key, row in sorted(rows.items(), key=lambda item: (due_date(*item), item[0])):
            if covered >= quota:
                break
            if key[0] in busy_bins or key[0] in chosen:
                continue
            chosen.append(key[0])
            covered += rows_per_bin[key[0]]
        return {"bins": chosen, "rows_due": rows_due, "quota": quota}

    async def action_start_todays_count(cls):
        """Create and start today's cycle count for each warehouse with bins due.

        Opens the count when there is one, the list of them when there are several, and says
        so when nothing is due.
        """
        Warehouse = get_model("Warehouse")
        env = env_ctx.get()
        today = await company_today(env.company_id)
        created = []
        for warehouse in await Warehouse.filter(company=env.company_id).all():
            plan = await cls.cycle_count_plan(warehouse, today)
            if not plan["bins"]:
                continue
            await warehouse.fetch_related("location_stock")
            count = (await cls.create(
                name=t("Cycle Count {date} · {warehouse}", date=readable_date(today), warehouse=warehouse.name),
                count_type="Cycle",
                location=warehouse.location_stock,
                bins=[["link", plan["bins"]]],
                product_filter="All",
                include_zero_stock=False,
                scheduled_date=today,
            ))[0]
            await count.action_start()
            created.append(count)
        if not created:
            return {
                "type": "notify",
                "color": "blue",
                "title": t("Nothing to count today"),
                "message": t("Every bin is within its counting interval and none has been flagged."),
            }
        if len(created) == 1:
            return await get_action(model="InventoryCount", record_id=created[0].id)
        return await get_action(
            model="InventoryCount",
            global_filter=f"Q(id__in={[c.id for c in created]})",
        )

    async def _create_adjustment_moves(self):
        """Create transfer moves for discrepancies using TransferMove.record().

        TransferMove.record() handles:
        1. Creating an immutable TransferMove record (audit trail)
        2. Creating CostLayer entries (valuation)
        3. Creating StockLedger entry (immutable ledger)
        4. Updating StockLevel with row locking

        Quantities are converted from the line's UoM to the product's base UoM
        before updating stock levels, ensuring consistent stock tracking.

        Inventory adjustments are allowed to create negative stock if the physical
        count shows less than the system expected, as this represents reality.
        """
        env = env_ctx.get()
        TransferMove = get_model("TransferMove")

        for line in self.lines or []:
            # Get difference converted to product's base UoM
            difference = await line.get_difference_in_product_uom()
            if difference == 0:
                continue

            await line.fetch_related("product_variant", "location", "lot", "owner", "package")

            # Adding tracked stock without a lot would strand it (unreservable).
            # Surface it here, per line, rather than letting TransferMove.record
            # raise a move-level error the counter can't map back to a row.
            if difference > 0 and not line.lot:
                await line.product_variant.fetch_related("product")
                if line.product_variant.product.tracking in ["Lot", "Serial"]:
                    raise UserError(
                        t(
                            "'{variant}' is lot/serial tracked — assign a "
                            "lot/serial number to its counted line before validating.",
                            variant=line.product_variant.name,
                        )
                    )

            # Determine source/dest based on adjustment direction
            # Positive difference = increase stock (dest_location set)
            # Negative difference = decrease stock (source_location set)
            if difference > 0:
                source_location = None
                dest_location = line.location
            else:
                source_location = line.location
                dest_location = None

            # Record the adjustment move
            # TransferMove.record() handles creating the move, cost layers,
            # stock ledger, and updating stock levels atomically
            await TransferMove.record(
                product_variant=line.product_variant,
                quantity=abs(difference),
                source_location=source_location,
                dest_location=dest_location,
                move_type="Adjustment",
                lot=line.lot,
                owner=line.owner,
                origin=self.name,
                allow_negative=True,  # Inventory adjustments may correct to lower values
            )

    async def action_cancel(self):
        """Cancel the inventory count."""
        if self.state == "Done":
            raise UserError("Cannot cancel a completed count.")

        self.state = "Cancelled"
        await self.save()

    async def action_draft(self):
        """Reset to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled counts can be reset to draft.")

        # Clear lines using bulk delete for efficiency
        InventoryCountLine = get_model("InventoryCountLine")
        await InventoryCountLine.filter(inventory_count=self).bulk_delete()

        self.state = "Draft"
        self.start_date = None
        self.end_date = None
        await self.save()

    async def action_import_count_lines(self):
        """Open the Import Count Lines wizard."""
        if self.state != "In Progress":
            raise UserError("Can only import count lines for counts that are in progress.")

        return {
            "type": "wizard",
            "model": "ImportCountLinesWizard",
            "title": "Import Count Lines",
            "ctx": {
                "active_id": self.id,
                "default_inventory_count": self.id,
            },
        }


class InventoryCountLine(Model):
    _verbose_name = "Inventory Count Line"
    _name_field = "product_variant"
    _order_by = ["id ASC"]
    _controlled_edits = [{
        "exclusions": ["counted_qty"],
        "condition": "Q(inventory_count__state__in=['In Progress', 'Done', 'Cancelled'])",
    }]

    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="lines",
        required=True,
        description="Inventory Count",
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="inventory_count_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        # Only a stock-tracked product has a counted quantity; a service has nothing on a shelf.
        filter="Q(track_inventory=True)",
    )
    product = ManyToOne(
        "Product",
        related_name="inventory_count_lines",
        description="Product",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
    )
    location = ManyToOne(
        "Location",
        related_name="inventory_count_lines",
        description="Bin",
        on_delete="RESTRICT",
        filter="Q(location_type='Storage')",
        hint="Where this stock is counted. Defaults to the count's location.",
    )
    lot = ManyToOne(
        "Lot",
        related_name="inventory_count_lines",
        description="Lot/Serial",
        on_delete="RESTRICT",
    )
    owner = ManyToOne(
        "Contact",
        related_name="inventory_count_lines_owner",
        description="Owner",
        on_delete="SET NULL",
    )
    package = ManyToOne(
        "Package",
        related_name="inventory_count_lines_package",
        description="Package",
        on_delete="SET NULL",
    )
    uom = ManyToOne(
        "UoM",
        related_name="inventory_count_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )
    expected_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Expected Qty",
        hint="Quantity according to system (in product's UoM)",
        suffix_field="uom",
    )
    counted_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Counted",
        hint="Actually counted quantity",
        suffix_field="uom",
    )
    request_reason = Selection(
        choices=["Short Pick", "Bin Emptied", "Negative Stock"],
        description="Why",
        hint="Why this row was asked to be counted, when it was not simply due.",
    )
    first_count = Float(
        nullable=True,
        precision="uom__rounding",
        description="First Count",
        suffix_field="uom",
        hint="On a blind count, what the first count said when it did not match the system.",
    )
    needs_recount = Boolean(
        default=False,
        description="Count Again",
        hint="The first count did not match the system; count this row again.",
    )
    matched = Boolean(
        default=False,
        description="Matched",
        hint="Whether the first count agreed with the system — what count accuracy measures.",
    )
    count_group = Selection(
        choices=["Top", "Regular", "Slow"],
        description="Counting Group",
        hint="The product's counting group when this line was counted.",
    )
    counted_at = Datetime(
        description="Counted At",
        hint="When the counted quantity was entered. The expected quantity is the stock "
        "at that moment, so stock moving during the count does not skew the adjustment.",
    )
    difference = Float(
        default=0.0,
        precision="uom__rounding",
        description="Difference",
        calculate="compute_difference",
        store=False,
    )
    row_color = Char(
        max_length=20,
        description="Row Color",
        calculate="compute_row_color",
        store=False,
    )

    async def create(cls, records):
        for record in records:
            if not record.get("location") and record.get("inventory_count"):
                count = record["inventory_count"]
                count_id = count if isinstance(count, int) else count.id
                parent = await get_model("InventoryCount").filter(id=count_id).first()
                if parent:
                    record["location"] = parent.location_id
        counted = [("counted_qty" in record and "expected_qty" not in record) for record in records]
        result = await super().create(records)
        await cls._take_expected_at_count([line for line, was in zip(result, counted) if was])
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        # A caller that sets the expected figure itself is the count's own mechanism
        # (`_settle_uncounted_lines`); everyone else entering a count gets it from stock.
        if "counted_qty" in vals and "expected_qty" not in vals:
            recounted = [line for line in records if line.needs_recount]
            if recounted:
                # The second count arrived: it stands, whatever it says.
                with elevate():
                    for line in recounted:
                        await line.update(needs_recount=False)
            await cls._take_expected_at_count(records)
        return result

    async def _take_expected_at_count(cls, lines):
        """Re-read each line's expected quantity from stock now, as its count is entered.

        Expected is captured when a count starts; while it is under way the warehouse keeps
        working, and a count compared with the start figure posts every pick and receipt in
        between as a stock error. Taken at the moment of counting, `counted - expected` is
        exactly the error, and moves after it are already in current stock.

        Only for an In Progress count — a Draft one has no count to compare yet, and a
        finished one is frozen.
        """
        by_count = {}
        for line in lines:
            await line.fetch_related("inventory_count")
            if line.inventory_count.state == "In Progress":
                by_count.setdefault(line.inventory_count.id, (line.inventory_count, []))[1].append(line)
        now = utc_now()
        for count, count_lines in by_count.values():
            current = await count._current_quantities(count_lines)
            # Elevated: a derived figure the line is frozen against users for.
            with elevate():
                for line in count_lines:
                    await line.update(expected_qty=current[line.id], counted_at=now)

    @Model.calculate("expected_qty", "counted_qty")
    async def compute_difference(self):
        for record in self:
            record.difference = record.counted_qty - record.expected_qty

    @Model.calculate("expected_qty", "counted_qty", "needs_recount", "inventory_count__count_type",
                     "inventory_count__state")
    async def compute_row_color(self):
        """Red where the count disagrees with the system — except on a blind count still under
        way, where a red row would tell the counter which figures are wrong. There only a row
        sent back for a recount is marked."""
        await self.fetch_related("inventory_count")
        for record in self:
            diff = record.counted_qty - record.expected_qty
            if record.inventory_count.count_type == "Cycle" and record.inventory_count.state != "Done":
                record.row_color = "orange" if record.needs_recount else None
            elif record.needs_recount:
                record.row_color = "orange"
            else:
                record.row_color = "red" if abs(diff) > 0.001 else None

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

    async def get_difference_in_product_uom(self) -> float:
        """Get the difference converted to product's base UoM.

        Returns:
            Difference in product's base UoM
        """
        difference = (self.counted_qty) - (self.expected_qty)
        if difference == 0:
            return 0

        await self.fetch_related("uom", "product_variant")
        if not self.uom or not self.product_variant:
            return difference

        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            return difference

        await product.fetch_related("uom")
        product_uom = product.uom
        if not product_uom:
            return difference

        # Same UoM - no conversion needed
        if self.uom.id == product_uom.id:
            return difference

        # Convert from line UoM to product UoM
        return await self.uom.convert(difference, product_uom)


class FkInventoryCountProduct(Model):
    """Junction table for InventoryCount products."""

    _verbose_name = "Inventory Count Product"

    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="product_links",
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="inventory_count_links",
        on_delete="CASCADE",
    )


class FkInventoryCountCategory(Model):
    """Junction table for InventoryCount categories."""

    _verbose_name = "Inventory Count Category"

    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="category_links",
        on_delete="CASCADE",
    )
    category = ManyToOne(
        "ProductCategory",
        related_name="inventory_count_links",
        on_delete="CASCADE",
    )


class FkInventoryCountBin(Model):
    """Junction table for InventoryCount <-> Location (the bins a count covers)."""

    _verbose_name = "Inventory Count Bin"

    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="bin_links",
        required=True,
        on_delete="CASCADE",
    )
    location = ManyToOne(
        "Location",
        related_name="inventory_count_bin_links",
        required=True,
        on_delete="CASCADE",
    )
