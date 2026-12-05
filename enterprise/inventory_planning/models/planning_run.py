# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import math
from datetime import date, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import FullfinityError
from fullfinity.engine.utils import round_float

from fullfinity.enterprise.inventory_planning.models._planned import PLANNED_PRODUCTS, is_planned
from fullfinity.enterprise.inventory_planning.models.bucketing import (
    bucket_index,
    build_buckets,
    build_forward_buckets,
    build_history_buckets,
)

_PENDING_TRANSFER_STATES = ["Draft", "Waiting", "Ready", "In Progress"]

# Where forecasts of one product overlap, which one a day's demand comes from: a forecast a
# planner entered (typed in the grid, or imported) over a generated one.
_FORECAST_PRECEDENCE = {"Statistical": 0, "Imported": 1, "Manual": 2}


def _lot_size(qty, multiple):
    """Round a net requirement UP to the order multiple (lot-sizing).

    Always up: a suggestion below the net requirement would not cover demand.
    """
    if qty <= 0:
        return 0.0
    if multiple and multiple > 0:
        # Settle the ratio before the ceiling. In binary floats 4.08 / 0.001 is
        # 4080.0000000000005, and ceiling that adds a whole spurious step (4.081 kg
        # for a 4.08 kg requirement). Nine digits is far finer than any real quantity.
        return round(math.ceil(round(qty / multiple, 9)) * multiple, 6)
    return qty


async def _uom_rounding_map(variant_ids):
    """UoM rounding step per variant id — one query.

    The plan is quoted in each product's own unit of measure, so that unit decides which
    quantities are even expressible: whole Units, or kilograms down to the gram. Shared by
    the netting (which rounds to it) and the grid (which formats to it) so the number a
    planner reads and the number the plan stores can never disagree. A variant whose
    product carries no UoM is simply absent.
    """
    if not variant_ids:
        return {}
    ProductVariant = get_model("ProductVariant")
    variants = await ProductVariant.filter(id__in=list(variant_ids)).prefetch_related("product", "product__uom").all()
    out = {}
    for variant in variants:
        product = variant.product
        uom = product.uom if product else None
        if uom and uom.rounding:
            out[variant.id] = uom.rounding
    return out


def _round_step(qty, step):
    """Snap a quantity to its unit of measure's rounding step.

    A plan expressed in Units may not say 19.08 of them, and one expressed in
    kilograms may not silently lose the gram. The step is the product's UoM
    `rounding`; with no step (a product carrying no UoM) the value is only tidied
    of binary-float noise, which is what the netting did before UoM was consulted.
    """
    if not step or step <= 0:
        return round(qty, 6)
    return round_float(qty, rounding=step)


class PlanningRun(Model):
    """A repeatable, auditable time-phased planning run.

    `action_compute` nets forecast + actual demand against on-hand and scheduled
    receipts bucket-by-bucket across the horizon and writes `SupplyPlanLine`s.
    `action_confirm_selected` turns chosen suggestions into real planned Buy /
    Transfer / Manufacture orders, reusing the existing replenishment creation
    helpers (which already branch by supply method).

    In a manufacturing context this grid is the Master Production Schedule
    (MPS); generically it is a supply plan. The run is deterministic and
    idempotent — recomputing with unchanged inputs produces identical lines.
    """

    _verbose_name = "Planning Run"
    # The run is the standing plan: recomputed nightly and on every grid change, re-scoped
    # (bucket/horizon) from the grid, and Computed is its resting state, not a final one.
    # Confirming suggestions writes the lines, never closes the run. Nothing locks.
    _controlled_edits = []
    _order_by = ["run_date DESC", "name DESC"]

    name = Char(max_length=255, required=True, description="Name")
    run_date = Date(
        required=True,
        default=lambda self: date.today(),
        description="Run Date",
    )
    bucket = Selection(
        choices=["Week", "Month"],
        default="Month",
        max_length=10,
        description="Bucket",
    )
    horizon_periods = Integer(
        default=6,
        description="Horizon (periods)",
        hint="How many buckets to plan ahead, e.g. 6 months or 12 weeks.",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="planning_runs",
        description="Warehouse",
        on_delete="SET NULL",
        hint="Optional scope. Leave empty to plan every warehouse.",
    )
    state = Selection(
        choices=["Draft", "Computed", "Confirmed"],
        default="Draft",
        max_length=20,
        description="Status",
        clone=False,
    )
    line_ids = OneToMany("SupplyPlanLine", related_name="run", description="Plan Lines")
    company = ManyToOne(
        "Company",
        related_name="planning_runs",
        on_delete="CASCADE",
        default=lambda self: self._default_company(),
        description="Company",
        required=True,
    )

    async def _default_company(self):
        # Scope to the planned warehouse's company when a warehouse is set (an all-warehouse
        # run leaves it blank), else the acting user's — never a company that disagrees with
        # the chosen warehouse, which the same-company reference check would reject.
        if self.warehouse_id:
            await self.fetch_related("warehouse", "warehouse__company")
            if self.warehouse and self.warehouse.company:
                return self.warehouse.company
        return await get_user_company(self)

    @Model.validate("horizon_periods")
    async def validate_horizon(self):
        if (self.horizon_periods) < 1:
            raise ValidationError("Horizon must be at least 1 period.")

    def _build_buckets(self):
        """Forward buckets for this run's bucket size and horizon period count."""
        anchor = self.run_date.replace(day=1) if self.bucket == "Month" else self.run_date
        return build_forward_buckets(anchor, self.horizon_periods or 6, self.bucket)

    # --- exposed for unit testing via get_model ---

    def build_buckets(cls, start, horizon_days, bucket):
        return build_buckets(start, horizon_days, bucket)

    def lot_size(cls, qty, multiple):
        return _lot_size(qty, multiple)

    # --- planning run ---

    @Model.client_callable
    async def action_compute(self):
        """Net demand vs. supply across the horizon and (re)write plan lines.

        Batched for scale: every static input (stock, pending moves, forecasts,
        BOMs) is fetched in a handful of queries up front, the netting runs
        in-memory in low-level-code order, and the plan lines are bulk-inserted
        in one call — no per-product queries, no per-line INSERTs.
        """
        SupplyPlanLine = get_model("SupplyPlanLine")

        buckets = self._build_buckets()
        if not buckets:
            raise UserError("The horizon produced no planning buckets.")

        # Idempotent: clear prior lines and rebuild deterministically.
        await SupplyPlanLine.filter(run=self.id).delete()

        targets = await self._collect_targets(buckets)
        # Pull in BOM components, assign low-level codes, and cache BOM lines so
        # a manufactured / kit product's planned production cascades into
        # component demand without re-querying.
        targets, low_level_code, bom_lines = await self._expand_bom_targets(targets)
        await self._resolve_locations(targets)
        # Default supply action per product from its Supply route, for products
        # with no replenishment rule (so a manufactured product suggests
        # Manufacture, not a hardcoded Buy).
        action_by_product = await self._resolve_supply_actions(targets)
        company_id = self.company_id

        variant_ids = list({t["variant"].id for t in targets.values()})
        location_ids = list({t["location"].id for t in targets.values() if t["location"]})
        warehouse_ids = list({t["warehouse"].id for t in targets.values()})

        opening_by = await self._batch_opening(variant_ids, location_ids)
        receipts_by = await self._batch_moves(variant_ids, location_ids, "in", buckets)
        demand_out_by = await self._batch_moves(variant_ids, location_ids, "out", buckets)
        forecast_by = await self._batch_forecast(variant_ids, warehouse_ids, buckets)
        rounding_by = await _uom_rounding_map(variant_ids)

        # Dependent demand accumulates as parents are netted, keyed by
        # (component_variant_id, warehouse_id, bucket_index). Low-level-code
        # order guarantees a component is netted after every parent.
        dependent_demand = {}
        lines_to_create = []
        # Pegging: raw (component, warehouse, bucket_idx, parent, qty) contributions.
        pegs = []
        order = sorted(targets.keys(), key=lambda k: (low_level_code.get(k[0], 0), k[0], k[1]))
        for key in order:
            self._net_target_sync(
                targets[key],
                buckets,
                company_id,
                dependent_demand,
                opening_by,
                receipts_by,
                demand_out_by,
                forecast_by,
                bom_lines,
                action_by_product,
                rounding_by,
                lines_to_create,
                pegs,
            )

        # Bulk-insert in chunks — Postgres caps a statement at 32767 bind
        # params, and each line carries ~18 columns.
        chunk = 500
        for i in range(0, len(lines_to_create), chunk):
            await SupplyPlanLine.create(lines_to_create[i : i + chunk])
        await self._write_pegs(pegs, buckets, company_id)
        await self.update(state="Computed")
        return len(targets)

    async def _write_pegs(self, pegs, buckets, company_id):
        """Persist demand pegging (component <- parent contributions) for drill-down."""
        SupplyPlanPeg = get_model("SupplyPlanPeg")
        await SupplyPlanPeg.filter(run=self.id).delete()
        if not pegs:
            return
        totals = {}
        for component_id, whid, rel_idx, parent_id, qty in pegs:
            k = (component_id, whid, rel_idx, parent_id)
            totals[k] = totals.get(k, 0.0) + qty
        rows = [
            {
                "run": self.id,
                "component_variant": component_id,
                "parent_variant": parent_id,
                "warehouse": whid,
                "bucket_date": buckets[rel_idx][0],
                "quantity": round(q, 6),
                "company": company_id,
            }
            for (component_id, whid, rel_idx, parent_id), q in totals.items()
        ]
        for i in range(0, len(rows), 500):
            await SupplyPlanPeg.create(rows[i : i + 500])

    async def _expand_bom_targets(self, targets):
        """Add BOM components as planning targets and assign low-level codes.

        Walks each target's bill of materials (the base `Bom`, used by kits and
        extended by mrp), adding every component as a target at the parent's
        warehouse and recording the deepest level it appears at. Cycle-guarded.
        BOM lines are cached (one query per distinct product) and returned so the
        explosion never re-queries. Products without a BOM contribute nothing —
        the plan degenerates to the flat per-product net.
        """
        Bom = get_model("Bom")

        low_level_code = {}
        expanded = dict(targets)
        bom_lines = {}  # variant_id -> [(component_variant_id, qty_per_unit)]
        bom_components = {}  # variant_id -> [component variant objects] for recursion

        async def load_bom(variant):
            vid = variant.id
            if vid in bom_lines:
                return
            bom_lines[vid] = []
            bom_components[vid] = []
            await variant.fetch_related("product")
            product = variant.product
            if not product:
                return
            bom = await Bom.find_bom(product=product.id, product_variant=vid)
            if not bom:
                return
            # Reuse the same component-line seam the cost/structure explosion reads from,
            # so "which components, how many per unit" is answered in one place.
            cached, comps = [], []
            for component, qty_per_unit, _uom in await bom.get_component_lines(variant):
                await component.fetch_related("product")
                if not is_planned(component.product):
                    continue  # a service or charge in a BOM has nothing to stock
                cached.append((component.id, qty_per_unit))
                comps.append(component)
            bom_lines[vid] = cached
            bom_components[vid] = comps

        async def visit(variant, warehouse, level, stack):
            vid = variant.id
            low_level_code[vid] = max(low_level_code.get(vid, 0), level)
            if vid in stack:
                raise UserError("Circular BOM reference detected while planning.")
            await load_bom(variant)
            for component in bom_components.get(vid, []):
                key = (component.id, warehouse.id)
                if key not in expanded:
                    expanded[key] = {
                        "variant": component,
                        "warehouse": warehouse,
                        "location": None,
                        "rule": None,
                    }
                await visit(component, warehouse, level + 1, stack | {vid})

        for _key, target in list(targets.items()):
            await visit(target["variant"], target["warehouse"], 0, frozenset())
        return expanded, low_level_code, bom_lines

    async def action_reset(self):
        """Return the run to Draft and clear its lines."""
        SupplyPlanLine = get_model("SupplyPlanLine")
        await SupplyPlanLine.filter(run=self.id).delete()
        await self.update(state="Draft")

    async def _collect_targets(self, buckets):
        """Gather (variant, warehouse) pairs to plan: forecast- and rule-driven."""
        DemandForecast = get_model("DemandForecast")
        ReplenishmentRule = get_model("ReplenishmentRule")

        horizon_start = buckets[0][0]
        horizon_end = buckets[-1][1]
        targets = {}

        # Scope to the run's company (the user's default company) so a
        # multi-company database never mixes another company's demand/supply.
        # The netting runs elevated (record rules are bypassed there), so the
        # company constraint must live on the query itself.
        company_warehouse_ids = await self._company_warehouse_ids()

        # Any forecast whose period overlaps the horizon — a month already under way when
        # the plan starts still has demand to plan for its remaining days.
        fc_qs = DemandForecast.filter(
            PLANNED_PRODUCTS,
            period_start__lt=horizon_end,
            period_end__gt=horizon_start,
        )
        if self.company_id:
            fc_qs = fc_qs.filter(company=self.company_id)  # DemandForecast has a company FK
        if self.warehouse_id:
            fc_qs = fc_qs.filter(warehouse=self.warehouse_id)
        for row in await fc_qs.prefetch_related("product_variant", "product_variant__product", "warehouse").all():
            if not row.product_variant_id or not row.warehouse_id:
                continue
            key = (row.product_variant_id, row.warehouse_id)
            targets.setdefault(
                key,
                {"variant": row.product_variant, "warehouse": row.warehouse, "location": None, "rule": None},
            )

        rule_qs = ReplenishmentRule.filter(PLANNED_PRODUCTS, active=True)
        if company_warehouse_ids is not None:
            # ReplenishmentRule has no company of its own; scope via its warehouse.
            rule_qs = rule_qs.filter(warehouse__in=company_warehouse_ids)
        if self.warehouse_id:
            rule_qs = rule_qs.filter(warehouse=self.warehouse_id)
        rules = await rule_qs.prefetch_related(
            "product_variant", "product_variant__product", "warehouse", "location", "source_location"
        ).all()
        for rule in rules:
            if not rule.product_variant_id or not rule.warehouse_id:
                continue
            key = (rule.product_variant_id, rule.warehouse_id)
            target = targets.setdefault(
                key,
                {"variant": rule.product_variant, "warehouse": rule.warehouse, "location": None, "rule": None},
            )
            target["rule"] = rule
            target["location"] = rule.location
        return targets

    async def _company_warehouse_ids(self):
        """Warehouse ids belonging to the run's company, or None for no scope."""
        if not self.company_id:
            return None
        Warehouse = get_model("Warehouse")
        return list(await Warehouse.filter(company=self.company_id).values_list("id", flat=True).all())

    async def _resolve_supply_actions(self, targets):
        """Map product_id -> default action (Manufacture/Buy/Transfer) from the
        product's Supply route. Used when a target has no replenishment rule, so
        a manufactured product suggests Manufacture rather than a hardcoded Buy.
        """
        product_ids = list({t["variant"].product_id for t in targets.values() if t["variant"].product_id})
        if not product_ids:
            return {}
        Product = get_model("Product")
        products = await Product.filter(id__in=product_ids).prefetch_related("routes", "routes__steps").all()

        out = {}
        for product in products:
            supply_routes = sorted(
                [r for r in (product.routes or []) if r.route_type == "Supply" and r.active],
                key=lambda r: r.sequence,
            )
            action = None
            for route in supply_routes:
                actions = [s.action for s in (route.steps or [])]
                if "Manufacture" in actions:
                    action = "Manufacture"
                elif "Buy" in actions:
                    action = "Buy"
                elif "Pull" in actions or "Push" in actions:
                    action = "Transfer"
                if action:
                    break
            if action:
                out[product.id] = action
        return out

    async def _resolve_locations(self, targets):
        """Resolve a stock location for every target (rule location or wh stock)."""
        Warehouse = get_model("Warehouse")
        need = {t["warehouse"].id for t in targets.values() if t["location"] is None}
        loc_by_wh = {}
        if need:
            whs = await Warehouse.filter(id__in=list(need)).prefetch_related("location_stock").all()
            loc_by_wh = {w.id: w.location_stock for w in whs}
        for t in targets.values():
            if t["location"] is None:
                t["location"] = loc_by_wh.get(t["warehouse"].id)

    async def _batch_opening(self, variant_ids, location_ids):
        """On-hand per (variant, location) — one query."""
        if not variant_ids or not location_ids:
            return {}
        StockLevel = get_model("StockLevel")
        rows = await StockLevel.filter(product_variant__in=variant_ids, location__in=location_ids).all()
        out = {}
        for r in rows:
            key = (r.product_variant_id, r.location_id)
            out[key] = out.get(key, 0.0) + r.quantity
        return out

    async def _batch_moves(self, variant_ids, location_ids, direction, buckets):
        """Pending transfer qty per (variant, location), bucketed — one query.

        `in` counts receipts (dest = location); `out` counts committed outgoing
        demand (source = location). Null-dated and before-horizon lines fold into
        the first bucket; lines beyond the horizon are dropped.
        """
        n = len(buckets)
        if not variant_ids or not location_ids:
            return {}
        TransferLine = get_model("TransferLine")
        loc_field = "dest_location__in" if direction == "in" else "source_location__in"
        lines = (
            await TransferLine.filter(
                product_variant__in=variant_ids,
                transfer__state__in=_PENDING_TRANSFER_STATES,
                **{loc_field: location_ids},
            )
            .prefetch_related("transfer")
            .all()
        )

        out = {}
        first_start = buckets[0][0]
        for line in lines:
            remaining = max(0.0, line.planned_qty - line.done_qty)
            if remaining <= 0:
                continue
            loc_id = line.dest_location_id if direction == "in" else line.source_location_id
            scheduled = line.transfer.scheduled_date if line.transfer else None
            moment = scheduled.date() if scheduled else first_start
            idx = bucket_index(moment, buckets)
            if idx is None:
                if moment < first_start:
                    idx = 0
                else:
                    continue
            key = (line.product_variant_id, loc_id)
            if key not in out:
                out[key] = [0.0] * n
            out[key][idx] += remaining
        return out

    async def _batch_forecast(self, variant_ids, warehouse_ids, buckets):
        """Forecast qty per (variant, warehouse), spread over the plan's buckets — one query.

        A forecast covers its own period — a week or a month — which need not line up with
        the plan's buckets: monthly forecasts feed a weekly plan, a planner types a week into
        a monthly forecast, a profile changes its bucket and leaves the old rows behind. So
        a forecast is read as a daily rate over its period, and each plan bucket receives
        the days it overlaps. Where forecasts of one product overlap, each day is counted
        ONCE: a planner's forecast over a generated one, and among equals the one written
        last. (Counting a forecast whole in the bucket its start falls in put a month's
        demand into one week and counted overlapping forecasts twice.)
        """
        n = len(buckets)
        if not variant_ids or not warehouse_ids or not n:
            return {}
        horizon_start, horizon_end = buckets[0][0], buckets[-1][1]
        DemandForecast = get_model("DemandForecast")
        qs = DemandForecast.filter(
            product_variant__in=variant_ids,
            warehouse__in=warehouse_ids,
            period_start__lt=horizon_end,
            period_end__gt=horizon_start,
        )
        if self.company_id:
            qs = qs.filter(company=self.company_id)
        rows_by = {}
        for row in await qs.all():
            rows_by.setdefault((row.product_variant_id, row.warehouse_id), []).append(row)

        span = (horizon_end - horizon_start).days
        bucket_of_day = [bucket_index(horizon_start + timedelta(days=d), buckets) for d in range(span)]

        def precedence(row):
            written = row.updated_date or row.created_date
            return (_FORECAST_PRECEDENCE.get(row.forecast_type, 0), epoch_seconds(written) if written else 0.0, row.id)

        out = {}
        for key, rows in rows_by.items():
            daily = [0.0] * span
            # Lowest precedence first, so a later row overwrites the days it shares.
            for row in sorted(rows, key=precedence):
                length = (row.period_end - row.period_start).days
                if length <= 0:
                    continue
                rate = row.quantity / length
                first = max(0, (row.period_start - horizon_start).days)
                last = min(span, (row.period_end - horizon_start).days)
                for d in range(first, last):
                    daily[d] = rate
            per_bucket = [0.0] * n
            for d, rate in enumerate(daily):
                idx = bucket_of_day[d]
                if rate and idx is not None:
                    per_bucket[idx] += rate
            out[key] = per_bucket
        return out

    def _net_target_sync(
        self,
        target,
        buckets,
        company_id,
        dependent_demand,
        opening_by,
        receipts_by,
        demand_out_by,
        forecast_by,
        bom_lines,
        action_by_product,
        rounding_by,
        lines_to_create,
        pegs,
    ):
        """Cumulative netting for one (variant, warehouse) target — in-memory.

        Reads all inputs from the pre-fetched lookups, appends one dict per
        bucket to `lines_to_create` (bulk-inserted by the caller), and explodes
        planned orders into the dependent-demand map for deeper levels.
        """
        variant = target["variant"]
        warehouse = target["warehouse"]
        rule = target["rule"]
        location = target["location"]
        if location is None:
            return  # No stock location to net against — skip.
        vid, lid, whid = variant.id, location.id, warehouse.id
        n = len(buckets)

        # Every quantity on this row is expressed in the product's unit of measure, so
        # that unit's rounding step is the grid the whole netting runs on.
        step = rounding_by.get(vid)
        safety = _round_step(rule.minimum_qty if rule else 0.0, step)
        # With no order multiple configured, the UoM step IS the multiple — you can order
        # a whole Unit or a gram of a kilogram, nothing finer. The old fallback of 1.0
        # rounded every product to whole units, quietly turning a 4.08 kg requirement
        # into a 5 kg order.
        qmult = (rule.quantity_multiple if rule and rule.quantity_multiple else None) or step or 0.0
        lead_days = rule.lead_days if rule else 0
        # Action: the rule's method wins; otherwise the product's Supply route
        # (Manufacture/Buy/Transfer); falling back to Buy.
        action = rule.replenish_method if rule else (action_by_product.get(variant.product_id) or "Buy")
        source_location_id = rule.source_location_id if rule else None

        opening = _round_step(opening_by.get((vid, lid), 0.0), step)
        receipts = receipts_by.get((vid, lid)) or [0.0] * n
        actual_out = demand_out_by.get((vid, lid)) or [0.0] * n
        forecast = forecast_by.get((vid, whid)) or [0.0] * n

        if variant.product and variant.product.is_kit:
            # A kit is never stocked or ordered: what is sold as a kit is picked as its
            # components. So its demand passes straight down, in the same period, as
            # demand for them — and the kit itself gets no plan line to order.
            demand = [
                max(_round_step(forecast[i], step), _round_step(actual_out[i], step))
                + _round_step(dependent_demand.get((vid, whid, i), 0.0), step)
                for i in range(n)
            ]
            passed = [(i, qty) for i, qty in enumerate(demand) if qty > 0]
            self._explode_sync(vid, whid, passed, 0, buckets, bom_lines, dependent_demand, pegs)
            return

        planned = []  # (bucket_index, suggested_qty) for the BOM explosion
        for i, (bucket_start, _bucket_end) in enumerate(buckets):
            # Snap every input to the UoM step first, so the netting arithmetic — and the
            # projected on-hand it carries forward — stays on that grid all the way down
            # instead of accumulating fractions a planner can never order or hold.
            forecast_demand = _round_step(forecast[i], step)
            actual_demand = _round_step(actual_out[i], step)
            # Dependent demand rolled down from parents already netted this run.
            dependent = _round_step(dependent_demand.get((vid, whid, i), 0.0), step)
            # Consume-forecast: gross *independent* demand is the larger of
            # forecast/actual; dependent demand is additive.
            demand = max(forecast_demand, actual_demand) + dependent
            scheduled_receipts = _round_step(receipts[i], step)

            available_before = opening + scheduled_receipts - demand
            net_requirement = max(0.0, safety - available_before)
            suggested_qty = _lot_size(net_requirement, qmult)
            projected_on_hand = available_before + suggested_qty
            release_date = bucket_start - timedelta(days=lead_days) if lead_days else bucket_start

            if suggested_qty > 0:
                planned.append((i, suggested_qty))

            lines_to_create.append(
                {
                    "run": self.id,
                    "product_variant": vid,
                    "warehouse": whid,
                    "location": lid,
                    "source_location": source_location_id,
                    "bucket_date": bucket_start,
                    "forecast_demand": forecast_demand,
                    "actual_demand": actual_demand,
                    "dependent_demand": dependent,
                    "scheduled_receipts": scheduled_receipts,
                    "opening_qty": opening,
                    "safety_stock": safety,
                    "net_requirement": _round_step(net_requirement, step),
                    "suggested_qty": suggested_qty,
                    "projected_on_hand": _round_step(projected_on_hand, step),
                    "suggested_action": action,
                    "lead_days": lead_days,
                    "release_date": release_date,
                    "company": company_id,
                }
            )
            # Carry the same value the row reports, so the running balance a planner
            # reads down the column is exactly the one the next bucket nets against.
            opening = _round_step(projected_on_hand, step)

        self._explode_sync(vid, whid, planned, lead_days, buckets, bom_lines, dependent_demand, pegs)

    def _explode_sync(self, vid, whid, planned, lead_days, buckets, bom_lines, dependent_demand, pegs):
        """Roll planned orders down one BOM level as component demand (in-memory).

        Component demand lands in the bucket containing the parent's planned-order
        release (offset by lead time), and each contribution is recorded in `pegs`
        so the dependent demand can be traced back to this parent. No-op for
        products without a BOM.
        """
        lines = bom_lines.get(vid)
        if not lines or not planned:
            return
        first_start = buckets[0][0]
        for bucket_idx, qty in planned:
            release_date = buckets[bucket_idx][0] - timedelta(days=lead_days or 0)
            rel_idx = bucket_index(release_date, buckets)
            if rel_idx is None:
                if release_date < first_start:
                    rel_idx = 0
                else:
                    continue
            for component_id, per_unit in lines:
                contribution = qty * per_unit
                k = (component_id, whid, rel_idx)
                dependent_demand[k] = dependent_demand.get(k, 0.0) + contribution
                pegs.append((component_id, whid, rel_idx, vid, contribution))

    # --- confirmation ---

    async def before_confirm(self, lines):
        """No-op extension point run before planned orders are created.

        The manufacturing tier (`mrp_capacity`) overrides this to inject a
        rough-cut capacity check and may return a list of warning strings.
        """
        return []

    @Model.client_callable
    async def action_confirm_selected(self, line_ids=None):
        """Create planned orders for selected suggestions, reusing replenishment.

        Selection is by explicit `line_ids`, else every line flagged `selected`.
        Only lines with a positive suggestion that have not already been
        confirmed are actioned. Returns a summary dict.
        """
        await self.fetch_related("line_ids")
        lines = list(self.line_ids or [])
        if line_ids:
            wanted = set(line_ids)
            lines = [l for l in lines if l.id in wanted]
        else:
            lines = [l for l in lines if l.selected]

        actionable = [l for l in lines if (l.suggested_qty) > 0 and not l.confirmed]
        warnings = await self.before_confirm(actionable)

        created = 0
        failures = {}  # (product_name, reason) -> count
        for line in actionable:
            # Resilient: one product that can't be ordered (e.g. no supply route,
            # no source stock) must not abort the whole batch. These are
            # pre-write validation errors, so catching them is transaction-safe.
            try:
                order = await line.create_planned_order()
            except FullfinityError as e:
                await line.fetch_related("product_variant")
                await line.product_variant.get_display_name()
                key = (line.product_variant.display_name, str(e))
                failures[key] = failures.get(key, 0) + 1
                continue
            if order is not None:
                await line.update(confirmed=True)
                created += 1

        failed = [{"product": name, "reason": reason, "count": count} for (name, reason), count in failures.items()]
        # The plan is a standing document — confirming some lines must not lock
        # it; it stays Computed so it can keep being refreshed.
        return {"created": created, "failed": failed, "warnings": warnings}

    @Model.client_callable
    async def apply_forecast_override(self, product_variant_id, warehouse_id, bucket_date, quantity):
        """Write a manual forecast override for one cell, then recompute.

        Powers inline editing of the forecast row in the planning grid. The
        override is a `Manual` `DemandForecast`, so a later statistical
        re-generation will not clobber it.
        """
        DemandForecast = get_model("DemandForecast")
        if isinstance(bucket_date, str):
            bucket_date = date.fromisoformat(bucket_date)
        if (quantity or 0) < 0:
            raise UserError("Forecast quantity cannot be negative.")

        # The cell is one period of THIS plan's bucket, so only a forecast of that same
        # length is the one being edited. Matching on the start date alone found a monthly
        # forecast for a week that began on the 1st and overwrote the month with the week.
        existing = await DemandForecast.filter(
            product_variant=product_variant_id,
            warehouse=warehouse_id,
            bucket=self.bucket,
            period_start=bucket_date,
        ).first()
        if existing is not None:
            await existing.update(quantity=quantity, forecast_type="Manual")
        else:
            period_start, period_end = build_forward_buckets(bucket_date, 1, self.bucket)[0]
            company_id = self.company_id
            await DemandForecast.create(
                product_variant=product_variant_id,
                warehouse=warehouse_id,
                bucket=self.bucket,
                period_start=period_start,
                period_end=period_end,
                quantity=quantity,
                statistical_qty=0.0,
                forecast_type="Manual",
                company=company_id,
            )
        await self.action_compute()
        return await get_model("SupplyPlanLine").grid_data(run_id=self.id)

    async def action_open_grid(self):
        """Open the time-bucketed planning grid scoped to this run."""
        if not self.id:
            return None
        return await get_action(
            identifier="supply_plan_grid_action",
            global_filter=f"Q(run__id__eq={self.id})",
            ctx={"default_run": self.id},
        )

    # --- standing "current plan" entry points (no document to create) ---

    async def get_or_create_current(cls, company_id=None):
        """Return the standing plan for the company, creating it on first use.

        The plan is a single, continuously-maintained document — users never
        create or pick one. This resolves (or lazily creates) it.
        """
        if company_id is None:
            # The company being acted for — NOT active_company_ids[0], which is just the
            # switcher's checkbox order and would pin the standing plan to an arbitrary
            # company in a multi-company database.
            company_id = env_ctx.get().company_id

        # `company_scope` so the lookup can see a plan that already exists for this company.
        # PlanningRun is company-scoped and `elevate()` does not lift that filter, so when
        # called for a company outside the switcher selection (the cron below iterates ALL
        # companies) the read returned None and this created a SECOND standing plan —
        # breaking the "single, continuously-maintained document" the whole model rests on.
        # A falsy company_id makes this a no-op, so the single-company path is unchanged.
        with as_company(company_id):
            qs = cls.filter(state__in=["Draft", "Computed"])
            if company_id:
                qs = qs.filter(company=company_id)
            run = await qs.order_by("run_date DESC", "id DESC").first()
            today = date.today()
            if run is None:
                run = await cls.create(
                    name="Current Plan",
                    run_date=today,
                    bucket="Month",
                    horizon_periods=6,
                    company=company_id,
                )
            elif run.run_date != today:
                # The standing plan is TODAY's plan: its periods are built from `run_date`,
                # and a date left at the plan's creation kept it recomputing the same — and
                # in time, only past — months. Rolled forward here because every way into
                # the standing plan comes through here; lines computed for the old date
                # are recomputed so the grid never shows periods that are not the plan's.
                was_computed = run.state == "Computed"
                await run.update(run_date=today)
                if was_computed:
                    await run.action_compute()
        return run

    @Model.client_callable
    async def update_horizon(cls, bucket=None, horizon_periods=None):
        """Re-scope the standing plan (bucket / horizon) and recompute it.

        Powers the grid's Week/Month and horizon controls so planning is not
        locked to a fixed granularity or window.
        """
        run = await cls.get_or_create_current()
        vals = {}
        if bucket in ("Week", "Month"):
            vals["bucket"] = bucket
        if horizon_periods:
            vals["horizon_periods"] = max(1, int(horizon_periods))
        if vals:
            await run.update(**vals)
        await run.action_compute()
        return await cls.open_planning()

    @Model.client_callable
    async def open_planning(cls, search=None):
        """Entry point for the Planning screen: resolve the current plan + grid.

        The grid shows only products that need action (manage-by-exception) — a
        small payload at any catalog size; a `search` term pulls in a specific
        product on demand. `has_data` reflects whether the plan has been computed
        at all (so a computed-but-nothing-to-order plan isn't mistaken for a
        fresh install).
        """
        SupplyPlanLine = get_model("SupplyPlanLine")
        run = await cls.get_or_create_current()
        grid = await SupplyPlanLine.grid_data(run_id=run.id, search=search)
        total_products = grid.get("total_products", 0)
        candidate_count = 0
        if total_products == 0:
            # Nothing computed yet — count products we *could* plan (sales history
            # or a reorder rule) to decide whether to offer "Generate Plan".
            candidate_count = await cls._plannable_count(run.company_id)
        return {
            "run_id": run.id,
            "state": run.state,
            "run_date": run.run_date.isoformat() if run.run_date else None,
            "bucket": run.bucket,
            "horizon_periods": run.horizon_periods,
            "has_data": total_products > 0,
            "candidate_count": candidate_count,
            "grid": grid,
        }
    async def _plannable_count(cls, company_id=None):
        """Distinct products that *could* be planned: sales history or a rule.

        Used only for the first-run empty state, before any forecast exists —
        otherwise we'd never offer "Generate Plan" on a fresh install (no
        forecasts yet) even when there's plenty of sales history to forecast.
        Scoped to the run's company.

        The window is the one a default forecast profile actually reads (12 monthly
        history buckets plus the open one), so this count is a promise generation can
        keep — a wider window here would offer a plan built from sales no profile looks at.
        """
        SaleOrderLine = get_model("SaleOrderLine")
        ReplenishmentRule = get_model("ReplenishmentRule")
        since = build_history_buckets(date.today(), 12, "Month")[0][0]

        sales_qs = SaleOrderLine.filter(
            PLANNED_PRODUCTS,
            order__state__in=["Confirmed", "Done"],
            order__date__gte=since,
            display_type="Product",
        )
        rule_qs = ReplenishmentRule.filter(PLANNED_PRODUCTS, active=True)
        if company_id:
            Warehouse = get_model("Warehouse")
            wh_ids = list(await Warehouse.filter(company=company_id).values_list("id", flat=True).all())
            sales_qs = sales_qs.filter(order__warehouse__in=wh_ids)
            rule_qs = rule_qs.filter(warehouse__in=wh_ids)
        sales_variants = set(await sales_qs.values_list("product_variant", flat=True).all())
        rule_variants = set(await rule_qs.values_list("product_variant", flat=True).all())
        sales_variants.discard(None)
        rule_variants.discard(None)
        return len(sales_variants | rule_variants)

    @Model.client_callable
    async def generate_now(cls):
        """One-click first run: forecast from sales history, then compute.

        Ensures a default forecast profile exists, generates statistical
        forecasts from confirmed sales, and computes the standing plan — so a
        user installing in the morning gets a full plan immediately rather than
        waiting for the nightly job. Returns the freshly computed grid.

        Reports what it actually produced (`forecasts_written`, `has_data`, and a
        `reason` when it produced nothing). The button is one click with no
        navigation, so a run that legitimately finds nothing to plan MUST say so —
        otherwise it returns 200, the same empty state re-renders, and the button
        looks broken.
        """
        ForecastProfile = get_model("ForecastProfile")
        SupplyPlanLine = get_model("SupplyPlanLine")

        profiles = await ForecastProfile.filter(active=True).all()
        if not profiles:
            default = await ForecastProfile.create(
                name="Default Forecast",
                forecast_method="Moving Average",
                bucket="Month",
                history_periods=12,
                horizon_periods=6,
                is_default=True,
                company=env_ctx.get().company_id,
            )
            profiles = [default]

        written = 0
        for profile in profiles:
            written += await profile.action_generate()

        run = await cls.get_or_create_current()
        await run.action_compute()
        grid = await SupplyPlanLine.grid_data(run_id=run.id)
        has_data = grid.get("total_products", 0) > 0
        reason = None
        if not has_data:
            reason = (
                t(
                    "No demand could be forecast and no reorder rules are set up. Confirm some "
                    "sales orders (from a warehouse in this company), or add a reorder rule to a "
                    "product, then generate again."
                )
                if not written
                else t(
                    "Forecasts were generated, but no product needs replenishment over the "
                    "current horizon — on-hand and incoming stock already cover demand."
                )
            )
        return {
            "run_id": run.id,
            "grid": grid,
            "forecasts_written": written,
            "has_data": has_data,
            "reason": reason,
        }

    async def run_scheduled_recompute(cls):
        """Cron: keep each company's standing plan fresh (forecasts refreshed separately).

        Iterate companies explicitly. A cron has no ambient company — active_company_ids
        is empty — so calling get_or_create_current() with no company would resolve to
        None and create a PlanningRun with a null company (NOT NULL violation). Passing
        each company's id also means a multi-company install recomputes every company's
        standing plan, not just one arbitrary current one.
        """
        Company = get_model("Company")
        count = 0
        for company in await Company.filter().all():
            # Scope the WHOLE iteration, not just the lookup: action_compute() reads this
            # company's stock, forecasts and orders, all company-scoped. Left unscoped it
            # would compute one company's plan from whatever the ambient selection exposed.
            with as_company(company.id):
                run = await cls.get_or_create_current(company_id=company.id)
                await run.action_compute()
            count += 1
        return count


class SupplyPlanLine(Model):
    """One row of the supply plan: product x bucket, mostly computed by the run.

    Persisted per run for auditability so a planner can see exactly how each
    suggestion was derived.
    """

    _verbose_name = "Supply Plan Line"
    _name_field = "product_variant"
    _order_by = ["product_variant ASC", "bucket_date ASC"]

    run = ManyToOne(
        "PlanningRun",
        related_name="line_ids",
        required=True,
        on_delete="CASCADE",
        description="Planning Run",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="supply_plan_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    uom = ManyToOne(
        "UoM",
        related_name="supply_plan_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
        related_field="product_variant__product__uom",
        store=False,
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="supply_plan_lines",
        description="Warehouse",
        on_delete="RESTRICT",
    )
    location = ManyToOne(
        "Location",
        related_name="supply_plan_lines",
        description="Location",
        on_delete="SET NULL",
    )
    source_location = ManyToOne(
        "Location",
        related_name="supply_plan_lines_source",
        description="Source Location",
        on_delete="SET NULL",
    )
    bucket_date = Date(description="Bucket")

    forecast_demand = Float(default=0.0, precision="uom__rounding", suffix_field="uom", description="Forecast Demand")
    actual_demand = Float(default=0.0, precision="uom__rounding", suffix_field="uom", description="Actual Demand")
    dependent_demand = Float(default=0.0, precision="uom__rounding", suffix_field="uom", description="Dependent Demand")
    scheduled_receipts = Float(
        default=0.0, precision="uom__rounding", suffix_field="uom", description="Scheduled Receipts"
    )
    opening_qty = Float(default=0.0, precision="uom__rounding", suffix_field="uom", description="Opening On-Hand")
    projected_on_hand = Float(
        default=0.0, precision="uom__rounding", suffix_field="uom", description="Projected On-Hand"
    )
    safety_stock = Float(default=0.0, precision="uom__rounding", suffix_field="uom", description="Safety Stock")
    net_requirement = Float(default=0.0, precision="uom__rounding", suffix_field="uom", description="Net Requirement")
    suggested_qty = Float(default=0.0, precision="uom__rounding", suffix_field="uom", description="Suggested Qty")
    suggested_action = Selection(
        choices=["Buy", "Transfer", "Manufacture"],
        default="Buy",
        max_length=20,
        description="Action",
    )
    lead_days = Integer(default=0, description="Lead Time (days)")
    release_date = Date(description="Release Date")

    selected = Boolean(default=False, description="Selected")
    confirmed = Boolean(default=False, description="Confirmed", clone=False)

    company = ManyToOne(
        "Company",
        related_name="supply_plan_lines",
        on_delete="CASCADE",
        description="Company",
    )

    async def create_planned_order(self):
        """Turn this suggestion into a planned order via the replenishment helpers.

        Builds an in-memory `ReplenishmentRule` carrying this line's product /
        location / method / lead time, then dispatches through the same
        supply-method branching the reorder-point machinery uses — Transfer
        creates an internal transfer; Buy / Manufacture route through the
        product's Supply route.
        """
        if (self.suggested_qty) <= 0:
            return None

        ReplenishmentRule = get_model("ReplenishmentRule")
        rule = await ReplenishmentRule.new(
            {
                "product_variant": self.product_variant_id,
                "location": self.location_id,
                "warehouse": self.warehouse_id,
                "source_location": self.source_location_id,
                "replenish_method": self.suggested_action,
                "lead_days": self.lead_days,
            },
            init_mode=False,
        )
        rule.suggested_qty = self.suggested_qty

        if self.suggested_action == "Transfer":
            return await rule._create_transfer()
        return await rule._dispatch_via_supply_route(self.suggested_action)

    async def set_selected(cls, line_id, selected):
        """Toggle a line's selection (used by the grid checkbox)."""
        line = await cls.filter(id=line_id).first()
        if line is None:
            raise MissingError("Plan line not found.")
        await line.update(selected=bool(selected))
        return {"id": line_id, "selected": bool(selected)}

    async def grid_data(cls, run_id=None, search=None):
        """Return the plan as a product x bucket matrix for the planning grid.

        The grid is an action surface (manage-by-exception): with no `search` it
        returns only products that need action — bounded and small even for a
        huge catalog. A `search` term instead returns products whose name matches
        (any status), so a planner can pull in a specific covered product on
        demand. `total_products` / `needs_action_count` drive the "N of M" summary.
        """
        empty = {"buckets": [], "products": [], "total_products": 0, "needs_action_count": 0}
        if run_id is None:
            return empty

        total_products = len(set(await cls.filter(run=run_id).values_list("product_variant", flat=True).all()))
        action_variant_ids = set(
            await cls.filter(run=run_id, suggested_qty__gt=0, confirmed=False)
            .values_list("product_variant", flat=True)
            .all()
        )
        meta = {"total_products": total_products, "needs_action_count": len(action_variant_ids)}

        line_qs = cls.filter(run=run_id)
        if search:
            match_ids = list(
                set(
                    await cls.filter(run=run_id, product_variant__product__name__icontains=search)
                    .values_list("product_variant", flat=True)
                    .all()
                )
            )
            if not match_ids:
                return {"buckets": [], "products": [], **meta}
            line_qs = line_qs.filter(product_variant__in=match_ids)
        else:
            if not action_variant_ids:
                return {"buckets": [], "products": [], **meta}
            line_qs = line_qs.filter(product_variant__in=list(action_variant_ids))

        lines = (
            await line_qs.prefetch_related("product_variant", "warehouse")
            .order_by("product_variant ASC", "bucket_date ASC")
            .all()
        )

        bucket_dates = sorted({l.bucket_date for l in lines if l.bucket_date})
        buckets = [b.isoformat() for b in bucket_dates]

        # Accuracy for every product in ONE query (no per-product N+1).
        accuracy = await cls._batch_accuracy({(l.product_variant_id, l.warehouse_id) for l in lines})
        # This payload never passes through serialize(), so the `precision="uom__rounding"`
        # declared on the quantity fields is not applied for us — the grid has to be told
        # the step and format to it, or it falls back to a flat 2 decimals for everything.
        rounding = await _uom_rounding_map({l.product_variant_id for l in lines})

        products = {}
        order = []
        for line in lines:
            key = line.product_variant_id
            if key not in products:
                await line.product_variant.get_display_name()
                mape_v, bias_v = accuracy.get((line.product_variant_id, line.warehouse_id), (None, None))
                products[key] = {
                    "variant_id": line.product_variant_id,
                    "product_id": line.product_variant.product_id,
                    "warehouse_id": line.warehouse_id,
                    "name": line.product_variant.display_name,
                    "uom_rounding": rounding.get(line.product_variant_id),
                    "suggested_action": line.suggested_action,
                    "mape": round(mape_v, 2) if mape_v is not None else None,
                    "bias": round(bias_v, 2) if bias_v is not None else None,
                    "cells": {},
                }
                order.append(key)
            products[key]["cells"][line.bucket_date.isoformat()] = {
                "line_id": line.id,
                "forecast_demand": line.forecast_demand,
                "actual_demand": line.actual_demand,
                "dependent_demand": line.dependent_demand,
                "scheduled_receipts": line.scheduled_receipts,
                "opening_qty": line.opening_qty,
                "projected_on_hand": line.projected_on_hand,
                "safety_stock": line.safety_stock,
                "net_requirement": line.net_requirement,
                "suggested_qty": line.suggested_qty,
                "release_date": line.release_date.isoformat() if line.release_date else None,
                "selected": line.selected,
                "confirmed": line.confirmed,
            }
        return {
            "buckets": buckets,
            "products": [products[k] for k in order],
            **meta,
        }

    async def _batch_accuracy(cls, pairs):
        """(error %, bias) per (variant, warehouse) over closed forecasts — one query."""
        if not pairs:
            return {}
        DemandForecast = get_model("DemandForecast")
        from collections import defaultdict
        from fullfinity.enterprise.inventory_planning.models.forecasting import (
            forecast_bias,
            forecast_error,
        )

        variant_ids = list({p[0] for p in pairs})
        warehouse_ids = list({p[1] for p in pairs})
        rows = (
            await DemandForecast.filter(
                product_variant__in=variant_ids,
                warehouse__in=warehouse_ids,
                is_closed=True,
            )
            .order_by("period_start ASC")
            .all()
        )

        series = defaultdict(lambda: ([], []))  # (variant, wh) -> (actuals, forecasts)
        for row in rows:
            key = (row.product_variant_id, row.warehouse_id)
            if key in pairs:
                series[key][0].append(row.actual_qty)
                series[key][1].append(row.quantity)

        result = {}
        for key, (actuals, forecasts) in series.items():
            m = forecast_error(actuals, forecasts)
            b = forecast_bias(actuals, forecasts)
            result[key] = (round(m, 2) if m is not None else None, round(b, 2) if b is not None else None)
        return result


class SupplyPlanPeg(Model):
    """Pegging: traces a component's dependent demand back to the parent product
    whose planned production generated it — one row per (component, warehouse,
    bucket, parent) contribution. Rewritten each compute (cleared first)."""

    _verbose_name = "Supply Plan Peg"
    _name_field = "component_variant"
    _order_by = ["component_variant ASC", "bucket_date ASC", "quantity DESC"]

    run = ManyToOne(
        "PlanningRun",
        related_name="pegs",
        required=True,
        on_delete="CASCADE",
        description="Planning Run",
    )
    component_variant = ManyToOne(
        "ProductVariant",
        related_name="supply_plan_pegs",
        required=True,
        on_delete="RESTRICT",
        description="Component",
    )
    parent_variant = ManyToOne(
        "ProductVariant",
        related_name="supply_plan_pegs_as_parent",
        required=True,
        on_delete="RESTRICT",
        description="Driven By",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="supply_plan_pegs",
        on_delete="RESTRICT",
        description="Warehouse",
    )
    bucket_date = Date(description="Bucket")
    quantity = Float(default=0.0, precision=6, description="Quantity", suffix_field="uom")
    company = ManyToOne(
        "Company",
        related_name="supply_plan_pegs",
        on_delete="CASCADE",
        description="Company",
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="supply_plan_pegs",
        description="Unit of Measure",
        related_field="component_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    @Model.client_callable
    async def peg_detail(cls, run_id, component_variant_id, warehouse_id, bucket_date):
        """Parent breakdown driving a component's dependent demand in a bucket.

        Powers the drill-down popover on a Dependent cell.
        """
        if isinstance(bucket_date, str):
            bucket_date = date.fromisoformat(bucket_date)
        pegs = (
            await cls.filter(
                run=run_id,
                component_variant=component_variant_id,
                warehouse=warehouse_id,
                bucket_date=bucket_date,
            )
            .prefetch_related("parent_variant")
            .order_by("quantity DESC")
            .all()
        )

        result = []
        for peg in pegs:
            if not peg.parent_variant_id:
                continue
            await peg.parent_variant.get_display_name()
            result.append(
                {
                    "parent_variant_id": peg.parent_variant_id,
                    "parent_name": peg.parent_variant.display_name,
                    "quantity": peg.quantity,
                }
            )
        return result

    @Model.client_callable
    async def peg_tree(cls, run_id, component_variant_id, warehouse_id, bucket_date, _depth=0, _visited=None):
        """Full multi-level where-used tree for a component's dependent demand.

        Each parent node recurses into *its* drivers (same bucket), so a planner
        sees the whole chain (component <- parent <- grandparent) at once.
        Cycle-guarded and depth-capped.
        """
        if isinstance(bucket_date, str):
            bucket_date = date.fromisoformat(bucket_date)
        if _visited is None:
            _visited = frozenset()
        if _depth > 12:
            return []

        pegs = (
            await cls.filter(
                run=run_id,
                component_variant=component_variant_id,
                warehouse=warehouse_id,
                bucket_date=bucket_date,
            )
            .prefetch_related("parent_variant")
            .order_by("quantity DESC")
            .all()
        )

        result = []
        for peg in pegs:
            pid = peg.parent_variant_id
            if not pid:
                continue
            await peg.parent_variant.get_display_name()
            children = []
            if pid not in _visited:
                children = await cls.peg_tree(
                    run_id,
                    pid,
                    warehouse_id,
                    bucket_date,
                    _depth + 1,
                    _visited | {pid},
                )
            result.append(
                {
                    "parent_variant_id": pid,
                    "parent_name": peg.parent_variant.display_name,
                    "quantity": peg.quantity,
                    "children": children,
                }
            )
        return result
