# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from collections import defaultdict
from datetime import date

from fullfinity.engine.base import *

from fullfinity.enterprise.inventory_planning.models.bucketing import (
    MONTH,
    add_months,
    bucket_index,
    build_forward_buckets,
    build_history_buckets,
)
from fullfinity.enterprise.inventory_planning.models._planned import PLANNED_PRODUCTS
from fullfinity.enterprise.inventory_planning.models.forecasting import (
    METHODS,
    forecast_bias,
    generate_forecast,
)

_PENDING_HISTORY_STATES = ["Confirmed", "Done"]


class ForecastProfile(Model):
    """Configuration controlling statistical forecast generation.

    A profile is matched to a specific product, a product category, or acts as
    the default. `action_generate` reads historical demand from confirmed sales
    and writes/updates `Statistical` `DemandForecast` rows across the horizon —
    idempotently, preserving any manual overrides.
    """

    _verbose_name = "Forecast Profile"
    _order_by = ["is_default DESC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    active = Boolean(default=True, description="Active")

    # Scope — most specific wins (product > category > default).
    product = ManyToOne(
        "Product",
        related_name="forecast_profiles",
        description="Product",
        on_delete="CASCADE",
        hint="Apply this profile to a single product. Leave empty to scope by category or as the default.",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="forecast_profiles",
        description="Product Category",
        on_delete="CASCADE",
    )
    is_default = Boolean(
        default=False,
        description="Default Profile",
        hint="Fallback profile applied to every product that has sales history.",
    )

    forecast_method = Selection(
        choices=METHODS,
        default="Moving Average",
        max_length=30,
        description="Forecast Method",
    )
    bucket = Selection(
        choices=["Week", "Month"],
        default="Month",
        max_length=10,
        description="Bucket",
    )
    history_periods = Integer(
        default=12,
        description="History Periods",
        hint="Number of complete past buckets of demand to learn from.",
    )
    horizon_periods = Integer(
        default=6,
        description="Horizon Periods",
        hint="Number of future buckets to forecast.",
    )
    season_length = Integer(
        default=12,
        description="Season Length",
        hint="Buckets per seasonal cycle (e.g. 12 months). Used by Holt-Winters.",
    )
    min_history = Integer(
        default=4,
        description="Minimum History",
        hint="Below this many history buckets, fall back to a moving average instead of emitting garbage.",
    )

    # Smoothing parameters.
    ma_window = Integer(default=3, description="Moving-Average Window")
    alpha = Float(default=0.3, precision=2, description="Alpha (level)")
    beta = Float(default=0.1, precision=2, description="Beta (trend)")
    gamma = Float(default=0.1, precision=2, description="Gamma (seasonality)")

    company = ManyToOne(
        "Company",
        related_name="forecast_profiles",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )

    @Model.validate("history_periods", "horizon_periods", "season_length")
    async def validate_periods(self):
        if self.history_periods is not None and self.history_periods < 1:
            raise ValidationError("History periods must be at least 1.")
        if self.horizon_periods is not None and self.horizon_periods < 1:
            raise ValidationError("Horizon periods must be at least 1.")
        if self.season_length is not None and self.season_length < 1:
            raise ValidationError("Season length must be at least 1.")

    # --- helpers exposed for unit testing via get_model ---

    def forecast_series(cls, method, history, horizon, **params):
        """Thin classmethod wrapper around the pure forecasting maths.

        Lets the deterministic core be exercised through `get_model` without an
        ORM round-trip.
        """
        return generate_forecast(method, history, horizon, **params)

    # --- generation run ---

    async def action_generate(self):
        """Generate / refresh statistical forecasts for this profile's scope.

        Reads confirmed sales history (no new capture), buckets it, runs the
        configured method across the horizon, and upserts `Statistical`
        `DemandForecast` rows. Returns the number of rows written or updated.
        """
        today = date.today()
        history_buckets = build_history_buckets(today, self.history_periods or 12, self.bucket)
        if not history_buckets:
            return 0
        forward_anchor = today.replace(day=1) if self.bucket == MONTH else today
        forward_buckets = build_forward_buckets(forward_anchor, self.horizon_periods or 6, self.bucket)
        if not forward_buckets:
            return 0

        series, meta, run_rate = await self._collect_history(history_buckets[0][0], today, history_buckets)

        params = dict(
            ma_window=self.ma_window or 3,
            alpha=self.alpha if self.alpha is not None else 0.3,
            beta=self.beta if self.beta is not None else 0.1,
            gamma=self.gamma if self.gamma is not None else 0.1,
            season_length=self.season_length or 12,
            min_history=self.min_history or 4,
        )

        written = 0
        # Deterministic iteration order -> reproducible runs. A product may appear in the
        # run-rate map only (all of its demand sits in the current, still-open bucket), so
        # iterate the union rather than the fitted series alone.
        for key in sorted(set(series) | set(run_rate)):
            history = series.get(key)
            variant, warehouse = meta[key]
            if history and any(history):
                # A product's history starts at its first sale. The months before it
                # existed are not months of zero demand: averaged in, they understated a
                # new product's forecast, and they hid how short its history really is
                # from the Minimum History fallback.
                first_sale = next(i for i, qty in enumerate(history) if qty)
                history = history[first_sale:]
                forecast = generate_forecast(self.forecast_method, history, len(forward_buckets), **params)
            else:
                # Nothing in any *complete* bucket — the product only started selling in the
                # current, still-open one. Forecasting zero would be wrong (and leaves a fresh
                # install with an empty plan), so carry the observed run rate forward flat
                # until a real period closes and the statistical fit takes over.
                rate = run_rate.get(key) or 0.0
                if rate <= 0:
                    continue
                forecast = [rate] * len(forward_buckets)
            for (period_start, period_end), qty in zip(forward_buckets, forecast):
                await self._upsert_statistical(variant, warehouse, period_start, period_end, qty)
                written += 1
        return written

    def _open_bucket(self, today):
        """The current, still-open bucket as ``(start, end)`` — or ``None``.

        Only Month histories have one: `build_history_buckets` anchors Week buckets on
        `today`, so the newest complete week already runs right up to it, whereas monthly
        history stops at the 1st of the current month and leaves up to a month of the most
        recent demand unseen.
        """
        if self.bucket != MONTH:
            return None
        start = today.replace(day=1)
        return start, add_months(start, 1).replace(day=1)

    async def _collect_history(self, oldest, today, history_buckets):
        """Aggregate confirmed sales demand into (variant, warehouse) bucket series.

        Returns ``(series, meta, run_rate)``. `series` holds demand per *complete* history
        bucket — the statistical fit deliberately never sees the current, half-finished one,
        which would understate demand and poison the forecast. `run_rate` holds that open
        bucket's demand scaled to a whole period (units so far / days elapsed x days in the
        bucket); it is the only demand signal a young database has, and `action_generate`
        falls back to it for products with no closed history yet.
        """
        SaleOrderLine = get_model("SaleOrderLine")

        qs = SaleOrderLine.filter(
            order__state__in=_PENDING_HISTORY_STATES,
            order__date__gte=oldest,
            order__date__lt=today,
            display_type="Product",
        ).filter(PLANNED_PRODUCTS)
        # A forecast profile belongs to a company and must forecast only from that
        # company's sales — otherwise a multi-company DB cross-contaminates one company's
        # demand with another's (and picks up demo sales in tests).
        if self.company_id:
            qs = qs.filter(order__company=self.company_id)
        if self.product_id:
            qs = qs.filter(product_variant__product=self.product_id)
        elif self.product_category_id:
            qs = qs.filter(product_variant__product__category=self.product_category_id)
        outranked = await self._outranked_scope()
        if outranked is None:
            return {}, {}, {}  # another default forecasts everything this one would
        products, categories = outranked
        if products:
            qs = qs.exclude(product_variant__product__in=products)
        if categories:
            qs = qs.exclude(product_variant__product__category__in=categories)

        # Elevated: sales history is the demand signal a planner forecasts from, and an
        # inventory manager need hold no Sales rights to plan stock. Only quantities, dates,
        # warehouses and variants leave this method — never an order's customer or prices.
        with elevate():
            lines = await qs.prefetch_related("order", "order__warehouse", "product_variant").all()

        n = len(history_buckets)
        series = defaultdict(lambda: [0.0] * n)
        open_bucket = self._open_bucket(today)
        open_qty = defaultdict(float)
        meta = {}
        for line in lines:
            order = line.order
            if not order or not order.warehouse_id or not line.product_variant_id:
                continue
            key = (line.product_variant_id, order.warehouse_id)
            # Record the product before the bucket test: a line in the open bucket still
            # names a (variant, warehouse) the run-rate fallback needs to emit rows for.
            if key not in meta:
                meta[key] = (line.product_variant, order.warehouse)
            idx = bucket_index(order.date, history_buckets)
            if idx is not None:
                series[key][idx] += line.quantity
            elif open_bucket and open_bucket[0] <= order.date < open_bucket[1]:
                open_qty[key] += line.quantity

        run_rate = {}
        if open_bucket:
            start, end = open_bucket
            # The query stops at `today`, so only whole elapsed days carry demand. On the
            # 1st of a month that is zero — no run rate, and none is needed (last month's
            # bucket just closed and the statistical fit has it).
            elapsed = (today - start).days
            if elapsed > 0:
                period_days = (end - start).days
                run_rate = {key: qty / elapsed * period_days for key, qty in open_qty.items() if qty > 0}
        return series, meta, run_rate

    def _rank(self):
        """How specific this profile is, and its place among profiles of the same scope.

        A product profile outranks a category profile, which outranks one with neither
        (the default). Two of the same scope are ordered by Default Profile, then by age.
        """
        specificity = 2 if self.product_id else 1 if self.product_category_id else 0
        return (specificity, bool(self.is_default), -self.id)

    async def _outranked_scope(self):
        """Products and categories another active profile of this company forecasts instead
        — or None when a higher-ranked default leaves this one nothing to forecast.

        Each product is forecast by ONE profile — the most specific that covers it. Left to
        every profile in scope, a product with its own profile was also forecast by its
        category's and the default's: with the same bucket the last writer won by run
        order, and with a different bucket both forecasts were planned.
        """
        mine = self._rank()
        others = await type(self).filter(active=True, company=self.company_id).exclude(id=self.id).all()
        products, categories = [], []
        for other in others:
            if other._rank() < mine:
                continue
            if other.product_id:
                if not self.product_id or other.product_id == self.product_id:
                    products.append(other.product_id)
            elif other.product_category_id:
                if not self.product_id and (
                    not self.product_category_id or other.product_category_id == self.product_category_id
                ):
                    categories.append(other.product_category_id)
            elif not self.product_id and not self.product_category_id:
                # A higher-ranked default: it forecasts everything this one would.
                return None
        return products, categories

    async def _upsert_statistical(self, variant, warehouse, period_start, period_end, qty):
        """Create or refresh a Statistical forecast row, preserving overrides."""
        DemandForecast = get_model("DemandForecast")
        company_id = self.company_id

        existing = await DemandForecast.filter(
            product_variant=variant.id,
            warehouse=warehouse.id,
            bucket=self.bucket,
            period_start=period_start,
        ).first()

        if existing is None:
            await DemandForecast.create(
                product_variant=variant.id,
                warehouse=warehouse.id,
                bucket=self.bucket,
                period_start=period_start,
                period_end=period_end,
                quantity=qty,
                statistical_qty=qty,
                forecast_type="Statistical",
                company=company_id,
            )
            return

        if existing.forecast_type == "Manual":
            # Manual forecast wins outright — only refresh the reference value.
            await existing.update(statistical_qty=qty)
            return

        prev_stat = existing.statistical_qty
        prev_qty = existing.quantity
        overridden = abs(prev_qty - prev_stat) > 1e-9
        vals = {
            "statistical_qty": qty,
            "period_end": period_end,
            "forecast_type": "Statistical",
        }
        if not overridden:
            vals["quantity"] = qty
        await existing.update(**vals)

    async def run_scheduled_generation(cls):
        """Cron entry point: generate forecasts for every active profile."""
        total = 0
        for profile in await cls.filter(active=True).all():
            total += await profile.action_generate()
        return total
