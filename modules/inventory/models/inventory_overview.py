from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.core.models.action_builder import get_action
from datetime import datetime, timedelta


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
        default_company_id = env.default_company_id

        # Currency always from default company
        Company = get_model("Company")
        if default_company_id:
            company = await Company.filter(id=default_company_id).prefetch_related("currency").first()
            if company and company.currency:
                defaults["currency"] = company.currency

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

        kpis["total_stock_value"] = sum((sl.quantity or 0) * (sl.unit_cost or 0) for sl in stocklevels)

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

        kpis["top_products"] = await cls._compute_top_products(stocklevels)
        kpis["replenishment_needed"] = await cls._compute_replenishment_needed(env, warehouse_id, company_ids)

        return kpis

    async def _compute_movement_trends(cls, env, today, location_ids=None, company_ids=None):
        """Compute stock movement trends for last 30 days using single GROUP BY query."""
        start_date = today - timedelta(days=29)

        # Build location filter clause
        location_filter = ""
        params = [start_date, today]
        if location_ids:
            # First set of placeholders for Receipt condition
            placeholders1 = ", ".join(f"${i + 3}" for i in range(len(location_ids)))
            # Second set of placeholders for Delivery condition
            offset = 3 + len(location_ids)
            placeholders2 = ", ".join(f"${i + offset}" for i in range(len(location_ids)))
            location_filter = f"""
                AND (
                    (move_type = 'Receipt' AND location_to_id IN ({placeholders1}))
                    OR (move_type = 'Delivery' AND location_from_id IN ({placeholders2}))
                )
            """
            params.extend(location_ids)
            params.extend(location_ids)  # Need twice for both conditions

        # Build company filter clause
        company_clause = ""
        if company_ids:
            placeholders = ", ".join(f"${i + len(params) + 1}" for i in range(len(company_ids)))
            company_clause = f"AND company_id IN ({placeholders})"
            params.extend(company_ids)

        query = f"""
            SELECT
                DATE(move_date) as day,
                move_type,
                COALESCE(SUM(quantity), 0) as total
            FROM transfermove
            WHERE move_date >= $1::date AND move_date < ($2::date + INTERVAL '1 day')
            {location_filter}
            {company_clause}
            GROUP BY DATE(move_date), move_type
            ORDER BY day
        """

        rows = await env.execute_sql(query, *params)

        # Build lookup from results
        day_data = {}
        for row in rows:
            day = row["day"]
            if day not in day_data:
                day_data[day] = {"Receipts": 0, "Deliveries": 0}
            if row["move_type"] == "Receipt":
                day_data[day]["Receipts"] = float(row["total"])
            elif row["move_type"] == "Delivery":
                day_data[day]["Deliveries"] = float(row["total"])

        # Generate all 30 days with data (fill in zeros for missing days)
        data = []
        for i in range(29, -1, -1):
            day = today - timedelta(days=i)
            day_values = day_data.get(day, {"Receipts": 0, "Deliveries": 0})
            data.append(
                {
                    "day": day.strftime("%d %b"),
                    "Receipts": day_values["Receipts"],
                    "Deliveries": day_values["Deliveries"],
                }
            )

        return data

    async def _compute_transfers_by_state(cls, env, warehouse_id=None, company_ids=None):
        """Compute transfers grouped by state using single GROUP BY query."""
        # Build filters
        conditions = []
        params = []
        if warehouse_id:
            params.append(warehouse_id)
            conditions.append(f"warehouse_id = ${len(params)}")
        if company_ids:
            placeholders = ", ".join(f"${i + len(params) + 1}" for i in range(len(company_ids)))
            conditions.append(f"company_id IN ({placeholders})")
            params.extend(company_ids)
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        query = f"""
            SELECT state, COUNT(*) as count
            FROM transfer
            {where_clause}
            GROUP BY state
            ORDER BY CASE state
                WHEN 'Draft' THEN 1
                WHEN 'Waiting' THEN 2
                WHEN 'Ready' THEN 3
                WHEN 'In Progress' THEN 4
                WHEN 'Done' THEN 5
                ELSE 6
            END
        """

        rows = await env.execute_sql(query, *params)

        data = []
        for row in rows:
            if row["count"] > 0:
                data.append(
                    {
                        "state": row["state"],
                        "Count": row["count"],
                    }
                )

        return data

    async def _compute_top_products(cls, stocklevels):
        """Compute top 5 products by stock value.

        Uses product_variant which should already be prefetched.
        """
        product_values = {}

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
            pname = product.name
            uom_name = product.uom.name if product.uom else ""
            value = (sl.quantity or 0) * (sl.unit_cost or 0)
            qty = sl.quantity or 0

            if pid not in product_values:
                product_values[pid] = {"id": pid, "name": pname, "qty": 0, "value": 0, "uom": uom_name}
            product_values[pid]["qty"] += qty
            product_values[pid]["value"] += value

        sorted_products = sorted(product_values.values(), key=lambda x: x["value"], reverse=True)[:5]

        return sorted_products

    async def _compute_replenishment_needed(cls, env, warehouse_id=None, company_ids=None):
        """Get items needing replenishment using single JOIN query."""
        # Build filters
        extra_clauses = ""
        params = []
        if warehouse_id:
            params.append(warehouse_id)
            extra_clauses += f" AND r.warehouse_id = ${len(params)}"
        if company_ids:
            placeholders = ", ".join(f"${i + len(params) + 1}" for i in range(len(company_ids)))
            extra_clauses += f" AND w.company_id IN ({placeholders})"
            params.extend(company_ids)

        query = f"""
            SELECT
                r.id,
                p.name as product_name,
                COALESCE(sl.quantity, 0) as current_qty,
                r.minimum_qty,
                r.maximum_qty
            FROM replenishmentrule r
            LEFT JOIN warehouse w ON w.id = r.warehouse_id
            LEFT JOIN stocklevel sl
                ON sl.product_variant_id = r.product_variant_id
                AND sl.location_id = r.location_id
            LEFT JOIN productvariant pv ON pv.id = r.product_variant_id
            LEFT JOIN product p ON p.id = pv.product_id
            WHERE r.active = true
            {extra_clauses}
            AND COALESCE(sl.quantity, 0) < r.minimum_qty
            ORDER BY (r.minimum_qty - COALESCE(sl.quantity, 0)) DESC
            LIMIT 10
        """

        rows = await env.execute_sql(query, *params)

        items = []
        for row in rows:
            current = float(row["current_qty"]) if row["current_qty"] else 0
            suggested = float(row["maximum_qty"]) - current if row["maximum_qty"] else 0
            items.append(
                {
                    "id": row["id"],
                    "product": row["product_name"] or "Unknown",
                    "current": current,
                    "min": float(row["minimum_qty"]) if row["minimum_qty"] else 0,
                    "suggested": suggested,
                }
            )

        return items

    async def _count_low_stock(cls, env, warehouse_id=None, company_ids=None):
        """Count low stock items using single JOIN query instead of N queries."""
        # Build filters
        extra_clauses = ""
        params = []
        if warehouse_id:
            params.append(warehouse_id)
            extra_clauses += f" AND r.warehouse_id = ${len(params)}"
        if company_ids:
            placeholders = ", ".join(f"${i + len(params) + 1}" for i in range(len(company_ids)))
            extra_clauses += f" AND w.company_id IN ({placeholders})"
            params.extend(company_ids)

        query = f"""
            SELECT COUNT(*)
            FROM replenishmentrule r
            LEFT JOIN warehouse w ON w.id = r.warehouse_id
            LEFT JOIN stocklevel sl
                ON sl.product_variant_id = r.product_variant_id
                AND sl.location_id = r.location_id
            WHERE r.active = true
            {extra_clauses}
            AND COALESCE(sl.quantity, 0) < r.minimum_qty
        """

        return await env.execute_sql_scalar(query, *params) or 0

    # === QUICK ACTIONS ===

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
