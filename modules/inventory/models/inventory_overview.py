# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.Q import Count, DateTrunc, Sum
from collections import defaultdict
from datetime import datetime, time, timedelta


class InventoryOverview(Model):
    """
    Inventory Overview - transient model for displaying KPIs and quick actions.

    All values are computed in _default_get since transient models don't
    persist and computed fields aren't triggered on form load.

    Supports warehouse filtering - when a warehouse is selected, all KPIs
    are filtered to that warehouse's locations.
    """

    _verbose_name = "Inventory Overview"
    _transient = True

    # Currency field for formatting monetary values in widgets
    currency = ManyToOne(
        "Currency",
        related_name="inventory_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )

    # Warehouse filter (optional - when set, filters all KPIs)
    warehouse = ManyToOne(
        "Warehouse",
        related_name="inventory_overviews",
        description="Warehouse",
        store=False,
        on_delete="SET NULL",
        hint="Filter all metrics by warehouse",
    )

    # Stock Value KPIs
    total_stock_value = Monetary(
        description="Total Stock Value",
        store=False,
        currency_field="currency",
    )
    products_in_stock = Integer(description="Products in Stock", store=False)
    low_stock_count = Integer(description="Low Stock Items", store=False)
    expiring_soon_count = Integer(description="Expiring Soon", store=False)

    # Transfers Pipeline KPIs
    pending_receipts = Integer(description="Pending Receipts", store=False)
    pending_deliveries = Integer(description="Pending Deliveries", store=False)
    backorders_count = Integer(description="Backorders", store=False)
    pending_counts = Integer(description="Pending Counts", store=False)

    # Chart Data (JSON fields)
    movement_trends = JSON(description="Movement Trends", store=False)
    transfers_by_state = JSON(description="Transfers by State", store=False)

    # Lists (JSON fields)
    top_products = JSON(description="Top Products by Value", store=False)
    replenishment_needed = JSON(description="Items Needing Replenishment", store=False)

    async def _default_get(cls, context=None):
        """
        Compute all KPI values when the overview is loaded.
        """
        defaults = await super()._default_get(context)

        env = env_ctx.get()
        company_ids = env.active_company_ids

        # Compute KPIs directly - queries are optimized
        kpis = await cls._compute_all_kpis(env, warehouse_id=None, company_ids=company_ids)
        defaults.update(kpis)

        return defaults

    @Model.ui_effect("warehouse")
    async def on_warehouse_change(self):
        """Recompute all KPIs when warehouse filter changes."""
        env = env_ctx.get()

        warehouse_id = None
        if self.warehouse:
            await self.fetch_related("warehouse")
            warehouse_id = self.warehouse.id

        company_ids = env.active_company_ids
        # Compute KPIs directly - queries are optimized
        kpis = await self._compute_all_kpis(env, warehouse_id=warehouse_id, company_ids=company_ids)

        # Update all KPI fields
        self.total_stock_value = kpis["total_stock_value"]
        self.products_in_stock = kpis["products_in_stock"]
        self.low_stock_count = kpis["low_stock_count"]
        self.expiring_soon_count = kpis["expiring_soon_count"]
        self.pending_receipts = kpis["pending_receipts"]
        self.pending_deliveries = kpis["pending_deliveries"]
        self.backorders_count = kpis["backorders_count"]
        self.pending_counts = kpis["pending_counts"]
        self.movement_trends = kpis["movement_trends"]
        self.transfers_by_state = kpis["transfers_by_state"]
        self.top_products = kpis["top_products"]
        self.replenishment_needed = kpis["replenishment_needed"]

    async def _compute_all_kpis(cls, env, warehouse_id=None, company_ids=None):
        """
        Compute all KPIs, optionally filtered by warehouse and company.

        Args:
            env: Environment context
            warehouse_id: Optional warehouse ID to filter by
            company_ids: Optional list of company IDs to filter by
        """
        kpis = {}

        # Get models
        StockLevel = get_model("StockLevel")
        Transfer = get_model("Transfer")
        ReplenishmentRule = get_model("ReplenishmentRule")
        Lot = get_model("Lot")
        InventoryCount = get_model("InventoryCount")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")

        currency = await get_user_company_currency(None)
        today = datetime.today().date()
        pending_states = ["Draft", "Waiting", "Ready", "In Progress"]

        # Build warehouse filter for transfers
        warehouse_filter = Q()
        if warehouse_id:
            warehouse_filter = Q(warehouse__id=warehouse_id)

        # Build company filter
        company_filter = Q()
        if company_ids:
            company_filter = Q(company__id__in=company_ids)

        # Get locations for stock filtering
        if warehouse_id:
            # Get all locations belonging to this warehouse
            warehouse = (
                await Warehouse.filter(id=warehouse_id)
                .prefetch_related(
                    "location_stock", "location_input", "location_output", "location_quality", "location_packing"
                )
                .first()
            )
            if warehouse:
                warehouse_loc_ids = [
                    loc.id
                    for loc in (
                        warehouse.location_stock,
                        warehouse.location_input,
                        warehouse.location_output,
                        warehouse.location_quality,
                        warehouse.location_packing,
                    )
                    if loc
                ]
                # Also get child locations
                child_locations = await Location.filter(
                    Q(warehouse__id=warehouse_id) & Q(location_type="Storage")
                ).all()
                warehouse_loc_ids.extend([loc.id for loc in child_locations])
                storage_loc_ids = list(set(warehouse_loc_ids))
            else:
                storage_loc_ids = []
        else:
            # All storage locations (filtered by company if set)
            loc_filter = Q(location_type="Storage")
            if company_ids:
                loc_filter = loc_filter & Q(company__id__in=company_ids)
            storage_locations = await Location.filter(loc_filter).all()
            storage_loc_ids = [loc.id for loc in storage_locations]

        # === STOCK VALUE KPIs ===

        if storage_loc_ids:
            # Skip computed fields - we only need quantity, unit_cost, and product_variant
            # (computed fields like incoming_quantity access location which isn't prefetched)
            stocklevels = (
                await StockLevel.filter(Q(location__id__in=storage_loc_ids))
                .prefetch_related("product_variant", "product_variant__product")
                .skip_calculated_fields()
                .all()
            )
        else:
            stocklevels = []

        # The value of the stock is its BOOK value: what the cost layers at these locations
        # hold (Σ total_cost — receipts in, issues out, value adjustments), the figure the
        # stock valuation accounts carry. A stock level's own `unit_cost` is not maintained
        # by the stock moves, so reading it showed a value of zero for every unit received.
        # Each layer is in its company's currency: add each currency up, then put every
        # subtotal in the overview's currency before they are added together.
        book_values = await cls._book_values(storage_loc_ids)
        value_by_currency = defaultdict(float)
        for (_variant_id, currency_id), value in book_values.items():
            value_by_currency[currency_id] += value
        kpis["total_stock_value"] = 0.0
        for currency_id, value in value_by_currency.items():
            kpis["total_stock_value"] += await amount_in(value, currency_id, currency, required=False)

        # Products in Stock - count unique product variants with positive stock
        if storage_loc_ids:
            kpis["products_in_stock"] = (
                await StockLevel.filter(Q(location__id__in=storage_loc_ids) & Q(quantity__gt=0))
                .distinct("product_variant")
                .count()
            )
        else:
            kpis["products_in_stock"] = 0

        # Low Stock Items - single JOIN query instead of N queries
        kpis["low_stock_count"] = await cls._count_low_stock(env, warehouse_id, company_ids)

        # Expiring Soon (30 days) - filtered by lots in warehouse locations
        alert_cutoff = today + timedelta(days=30)
        if storage_loc_ids:
            # Get lot IDs that have stock levels in the filtered locations
            lot_ids_in_warehouse = (
                await StockLevel.filter(Q(location__id__in=storage_loc_ids) & Q(lot__isnull=False))
                .values_list("lot", flat=True)
                .all()
            )
            lot_ids_in_warehouse = list(set(lot_ids_in_warehouse))

            if lot_ids_in_warehouse:
                kpis["expiring_soon_count"] = await Lot.filter(
                    Q(alert_date__lte=alert_cutoff) & Q(alert_date__gte=today) & Q(id__in=lot_ids_in_warehouse)
                ).count()
            else:
                kpis["expiring_soon_count"] = 0
        else:
            kpis["expiring_soon_count"] = 0

        # === TRANSFERS PIPELINE KPIs ===

        # Pending Receipts
        kpis["pending_receipts"] = await Transfer.filter(
            Q(transfer_type__direction="Inbound") & Q(state__in=pending_states) & warehouse_filter & company_filter
        ).count()

        # Pending Deliveries
        kpis["pending_deliveries"] = await Transfer.filter(
            Q(transfer_type__direction="Outbound") & Q(state__in=pending_states) & warehouse_filter & company_filter
        ).count()

        # Backorders
        kpis["backorders_count"] = await Transfer.filter(
            Q(backorder_of__isnull=False) & Q(state__in=pending_states) & warehouse_filter & company_filter
        ).count()

        # Pending Counts
        if storage_loc_ids:
            kpis["pending_counts"] = await InventoryCount.filter(
                Q(state__in=["Draft", "In Progress"]) & Q(location__id__in=storage_loc_ids) & company_filter
            ).count()
        else:
            kpis["pending_counts"] = await InventoryCount.filter(
                Q(state__in=["Draft", "In Progress"]) & company_filter
            ).count()

        # === CHARTS ===

        kpis["movement_trends"] = await cls._compute_movement_trends(env, today, storage_loc_ids, company_ids)
        kpis["transfers_by_state"] = await cls._compute_transfers_by_state(env, warehouse_id, company_ids)

        # === LISTS ===

        kpis["top_products"] = await cls._compute_top_products(stocklevels, currency, book_values)
        kpis["replenishment_needed"] = await cls._compute_replenishment_needed(env, warehouse_id, company_ids)

        return kpis

    async def _compute_movement_trends(cls, env, today, location_ids=None, company_ids=None):
        """Stock movement trends for the last 30 days, summed per day and move type.

        Read through the ORM so a user sees the moves they may read: record rules and
        company isolation apply, which a raw query skipped.
        """
        start_date = today - timedelta(days=29)

        filter_q = Q(move_type__in=["Receipt", "Delivery"])
        if location_ids:
            filter_q &= (Q(move_type="Receipt") & Q(location_to__id__in=location_ids)) | (
                Q(move_type="Delivery") & Q(location_from__id__in=location_ids)
            )
        if company_ids:
            filter_q &= Q(company__id__in=company_ids)
        # A move's moment is stored in UTC and bucketed on the READER's calendar day, so the
        # window is read a day wider on each side; only the 30 days drawn below are kept.
        filter_q &= Q(move_date__gte=datetime.combine(start_date - timedelta(days=1), time.min))
        filter_q &= Q(move_date__lt=datetime.combine(today + timedelta(days=2), time.min))

        totals = await (
            get_model("TransferMove")
            .filter(filter_q)
            .annotate(day=DateTrunc("day", "move_date"))
            .sum_by("quantity", "day", "move_type")
        )

        # Build lookup from results
        day_data = {}
        for (day, move_type), total in totals.items():
            day = day.date() if isinstance(day, datetime) else day
            values = day_data.setdefault(day, {"Receipts": 0, "Deliveries": 0})
            if move_type == "Receipt":
                values["Receipts"] = float(total)
            elif move_type == "Delivery":
                values["Deliveries"] = float(total)

        # Generate all 30 days with data (fill in zeros for missing days)
        data = []
        for i in range(29, -1, -1):
            day = today - timedelta(days=i)
            day_values = day_data.get(day, {"Receipts": 0, "Deliveries": 0})
            data.append(
                {
                    "day": format_localized(day, "%d %b"),
                    "Receipts": day_values["Receipts"],
                    "Deliveries": day_values["Deliveries"],
                }
            )

        return data

    async def _compute_transfers_by_state(cls, env, warehouse_id=None, company_ids=None):
        """Transfers counted per state, in workflow order."""
        filter_q = Q()
        if warehouse_id:
            filter_q &= Q(warehouse__id=warehouse_id)
        if company_ids:
            filter_q &= Q(company__id__in=company_ids)

        rows = await (
            get_model("Transfer")
            .filter(filter_q)
            .order_by()
            .annotate(count=Count("id"))
            .group_by("state")
            .all()
        )

        order = ["Draft", "Waiting", "Ready", "In Progress", "Done"]
        rows = sorted(
            rows, key=lambda row: order.index(row["state"]) if row["state"] in order else len(order)
        )
        return [{"state": row["state"], "Count": int(row["count"])} for row in rows if row["count"]]

    async def _book_values(cls, location_ids):
        """{(variant id, currency id): book value} of the stock at ``location_ids`` — the
        cost layers' Σ total_cost there. An issue is written at the location it leaves and
        a relocation mirrors its value onto the destination, so the sum at a location is
        exactly the value still held there."""
        if not location_ids:
            return {}
        rows = await (
            get_model("CostLayer")
            .filter(Q(location__id__in=list(location_ids)))
            .order_by()
            .annotate(value=Sum("total_cost"))
            .group_by("product_variant__id", "currency__id")
            .all()
        )
        return {
            (row["product_variant__id"], row["currency__id"]): float(row["value"] or 0.0)
            for row in rows
        }

    async def _compute_top_products(cls, stocklevels, currency, book_values):
        """Compute top 5 products by stock value.

        Uses product_variant which should already be prefetched. Quantities come from the
        stock levels, values from ``book_values`` (`_book_values`), each in its own
        currency, so each product's value is added up per currency and converted into the
        overview's before the products are ranked.
        """
        product_values = {}
        values_by_currency = defaultdict(float)
        variant_of = {}

        for sl in stocklevels:
            if not sl.quantity or sl.quantity <= 0:
                continue

            # Use product_variant which is prefetched
            if not sl.product_variant:
                continue

            # Get product from variant (need to fetch if not already)
            await sl.product_variant.fetch_related("product", "product__uom")
            product = sl.product_variant.product
            if not product:
                continue

            pid = product.id
            if pid not in product_values:
                product_values[pid] = {
                    "id": pid,
                    "name": product.name,
                    "qty": 0,
                    "value": 0,
                    "uom": product.uom.name if product.uom else "",
                }
            product_values[pid]["qty"] += sl.quantity
            variant_of[sl.product_variant.id] = pid

        for (variant_id, currency_id), value in book_values.items():
            if variant_id in variant_of:
                values_by_currency[(variant_of[variant_id], currency_id)] += value

        for (pid, currency_id), value in values_by_currency.items():
            product_values[pid]["value"] += await amount_in(value, currency_id, currency, required=False)

        sorted_products = sorted(product_values.values(), key=lambda x: x["value"], reverse=True)[:5]

        return sorted_products

    async def _low_stock_rules(cls, warehouse_id=None, company_ids=None):
        """Active replenishment rules whose location holds less than their minimum, as
        (rule, on-hand) pairs, the largest shortfall first.

        On-hand is the location's whole stock of the variant — every lot, owner and
        package row summed — which is what the rule itself reports as its current
        quantity (`StockLevel.get_quantity`). One grouped query serves every rule.
        """
        filter_q = Q(active=True)
        if warehouse_id:
            filter_q &= Q(warehouse__id=warehouse_id)
        if company_ids:
            filter_q &= Q(warehouse__company__id__in=company_ids)
        rules = await get_model("ReplenishmentRule").filter(filter_q).prefetch_related("product_variant", "product_variant__product").all()
        if not rules:
            return []

        on_hand = await (
            get_model("StockLevel")
            .filter(
                Q(product_variant__id__in=list({rule.product_variant_id for rule in rules}))
                & Q(location__id__in=list({rule.location_id for rule in rules}))
            )
            .sum_by("quantity", "product_variant__id", "location__id")
        )

        short = []
        for rule in rules:
            current = float(on_hand.get((rule.product_variant_id, rule.location_id), 0.0))
            if current < rule.minimum_qty:
                short.append((rule, current))
        short.sort(key=lambda pair: pair[0].minimum_qty - pair[1], reverse=True)
        return short

    async def _compute_replenishment_needed(cls, env, warehouse_id=None, company_ids=None):
        """The ten replenishment rules furthest below their minimum."""
        items = []
        for rule, current in (await cls._low_stock_rules(warehouse_id, company_ids))[:10]:
            variant = rule.product_variant
            items.append(
                {
                    "id": rule.id,
                    "product": (variant.product.name if variant and variant.product else None) or "Unknown",
                    "current": current,
                    "min": float(rule.minimum_qty),
                    "suggested": float(rule.maximum_qty) - current if rule.maximum_qty else 0,
                }
            )
        return items

    async def _count_low_stock(cls, env, warehouse_id=None, company_ids=None):
        """Count the replenishment rules below their minimum."""
        return len(await cls._low_stock_rules(warehouse_id, company_ids))

    # === QUICK ACTIONS ===

    async def action_open_product(self, item_id=None, **kwargs):
        """Open the product behind a row of the overview lists."""
        if not item_id:
            raise UserError("No product specified.")
        return await get_action(identifier="product_action", model="Product", record_id=item_id)

    async def action_open_replenishment_rule(self, item_id=None, **kwargs):
        """Open the replenishment rule behind a row of the overview lists."""
        if not item_id:
            raise UserError("No replenishment rule specified.")
        return await get_action(identifier="replenishmentrule_action", model="ReplenishmentRule", record_id=item_id)

    async def action_new_receipt(self):
        """Create a new receipt transfer."""
        ctx = {}
        if self.warehouse:
            await self.fetch_related("warehouse")
            ctx["default_warehouse"] = self.warehouse.id
        return await get_action(
            identifier="receipt_transfer_action",
            model="Transfer",
            record_id="new",
            ctx=ctx,
        )

    async def action_new_delivery(self):
        """Create a new delivery transfer."""
        ctx = {}
        if self.warehouse:
            await self.fetch_related("warehouse")
            ctx["default_warehouse"] = self.warehouse.id
        return await get_action(
            identifier="delivery_transfer_action",
            model="Transfer",
            record_id="new",
            ctx=ctx,
        )

    async def action_new_internal_transfer(self):
        """Create a new internal transfer."""
        ctx = {}
        if self.warehouse:
            await self.fetch_related("warehouse")
            ctx["default_warehouse"] = self.warehouse.id
        return await get_action(
            identifier="internal_transfer_action",
            model="Transfer",
            record_id="new",
            ctx=ctx,
        )

    async def action_view_stock(self):
        """View all stock levels."""
        if self.warehouse:
            await self.fetch_related("warehouse")
            return await get_action(
                identifier="stocklevel_action",
                global_filter=f"Q(location__warehouse__id={self.warehouse.id})",
            )
        return await get_action(identifier="stocklevel_action")

    async def action_view_receipts(self):
        """View pending receipts."""
        base_filter = "Q(state__in=['Draft','Waiting','Ready','In Progress'])"
        if self.warehouse:
            await self.fetch_related("warehouse")
            base_filter = f"{base_filter} & Q(warehouse__id={self.warehouse.id})"
        return await get_action(
            identifier="receipt_transfer_action",
            global_filter=base_filter,
        )

    async def action_view_deliveries(self):
        """View pending deliveries."""
        base_filter = "Q(state__in=['Draft','Waiting','Ready','In Progress'])"
        if self.warehouse:
            await self.fetch_related("warehouse")
            base_filter = f"{base_filter} & Q(warehouse__id={self.warehouse.id})"
        return await get_action(
            identifier="delivery_transfer_action",
            global_filter=base_filter,
        )

    async def action_view_backorders(self):
        """View backorder transfers."""
        base_filter = "Q(backorder_of__isnull=False) & Q(state__in=['Draft','Waiting','Ready','In Progress'])"
        if self.warehouse:
            await self.fetch_related("warehouse")
            base_filter = f"{base_filter} & Q(warehouse__id={self.warehouse.id})"
        return await get_action(
            identifier="transfer_action",
            global_filter=base_filter,
        )

    async def action_view_low_stock(self):
        """View replenishment rules for low stock items."""
        if self.warehouse:
            await self.fetch_related("warehouse")
            return await get_action(
                identifier="replenishmentrule_action",
                global_filter=f"Q(warehouse__id={self.warehouse.id})",
            )
        return await get_action(
            identifier="replenishmentrule_action",
        )

    async def action_view_expiring(self):
        """View lots expiring soon."""
        return await get_action(
            identifier="lot_action",
        )

    async def action_view_counts(self):
        """View pending inventory counts."""
        base_filter = "Q(state__in=['Draft','In Progress'])"
        if self.warehouse:
            await self.fetch_related("warehouse", "warehouse__location_stock")
            if self.warehouse.location_stock:
                base_filter = f"{base_filter} & Q(location__id={self.warehouse.location_stock.id})"
        return await get_action(
            identifier="inventory_count_action",
            global_filter=base_filter,
        )
