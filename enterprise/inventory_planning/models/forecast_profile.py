from collections import defaultdict
from datetime import date

from fullfinity.engine.base import *

from fullfinity.enterprise.inventory_planning.models.bucketing import (
    MONTH,
    bucket_index,
    build_forward_buckets,
    build_history_buckets,
)
from fullfinity.enterprise.inventory_planning.models.forecasting import (
    METHODS,
    forecast_bias,
    generate_forecast,
    mape,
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

        series, meta = await self._collect_history(history_buckets[0][0], today, history_buckets)

        params = dict(
            ma_window=self.ma_window or 3,
            alpha=self.alpha if self.alpha is not None else 0.3,
            beta=self.beta if self.beta is not None else 0.1,
            gamma=self.gamma if self.gamma is not None else 0.1,
            season_length=self.season_length or 12,
            min_history=self.min_history or 4,
        )

        written = 0
        # Deterministic iteration order -> reproducible runs.
        for key in sorted(series.keys()):
            history = series[key]
            variant, warehouse = meta[key]
            forecast = generate_forecast(self.forecast_method, history, len(forward_buckets), **params)
            for (period_start, period_end), qty in zip(forward_buckets, forecast):
                await self._upsert_statistical(variant, warehouse, period_start, period_end, qty)
                written += 1
        return written

    async def _collect_history(self, oldest, today, history_buckets):
        """Aggregate confirmed sales demand into (variant, warehouse) bucket series."""
        SaleOrderLine = get_model("SaleOrderLine")

        qs = SaleOrderLine.filter(
            order__state__in=_PENDING_HISTORY_STATES,
            order__date__gte=oldest,
            order__date__lt=today,
            display_type="Product",
        )
        if self.product_id:
            qs = qs.filter(product_variant__product=self.product_id)
        elif self.product_category_id:
            qs = qs.filter(product_variant__product__category=self.product_category_id)

        lines = await qs.prefetch_related("order", "order__warehouse", "product_variant").all()

        n = len(history_buckets)
        series = defaultdict(lambda: [0.0] * n)
        meta = {}
        for line in lines:
            order = line.order
            if not order or not order.warehouse_id or not line.product_variant_id:
                continue
            idx = bucket_index(order.date, history_buckets)
            if idx is None:
                continue
            key = (line.product_variant_id, order.warehouse_id)
            series[key][idx] += line.quantity or 0.0
            if key not in meta:
                meta[key] = (line.product_variant, order.warehouse)
        return series, meta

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

        prev_stat = existing.statistical_qty or 0.0
        prev_qty = existing.quantity or 0.0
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
