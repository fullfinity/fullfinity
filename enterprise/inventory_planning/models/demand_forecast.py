from datetime import date

from fullfinity.engine.base import *

from fullfinity.enterprise.inventory_planning.models.forecasting import (
    forecast_bias,
    mape,
)


class DemandForecast(Model):
    """Expected future demand for a product x warehouse x bucket.

    The authoritative, planner-editable value is `quantity`. For statistically
    generated rows the raw generated number is kept separately in
    `statistical_qty` so that a manual override in `quantity` stays visible and
    is never clobbered when forecasts are re-generated.
    """

    _verbose_name = "Demand Forecast"
    _order_by = ["period_start ASC", "product_variant ASC"]

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="demand_forecasts",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    product = ManyToOne(
        "Product",
        related_name="demand_forecasts",
        description="Product Template",
        on_delete="CASCADE",
        related_field="product_variant__product",
        store=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="demand_forecasts",
        description="Unit of Measure",
        on_delete="RESTRICT",
        related_field="product_variant__product__uom",
        store=False,
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="demand_forecasts",
        required=True,
        description="Warehouse",
        on_delete="RESTRICT",
    )

    bucket = Selection(
        choices=["Week", "Month"],
        default="Month",
        max_length=10,
        description="Bucket",
    )
    period_start = Date(required=True, description="Period Start")
    period_end = Date(required=True, description="Period End")

    quantity = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Forecast Quantity",
        hint="The forecast value used by planning. Editable — a manual override here is preserved across re-generation.",
    )
    statistical_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Statistical Quantity",
        hint="Raw generated number, kept separate from `quantity` so manual overrides remain visible.",
    )
    forecast_type = Selection(
        choices=["Statistical", "Manual", "Imported"],
        default="Manual",
        max_length=20,
        description="Source",
    )
    is_overridden = Boolean(
        default=False,
        description="Overridden",
        calculate="compute_is_overridden",
        store=True,
        hint="Statistical row whose quantity was manually edited away from the generated value.",
    )

    # --- accuracy (filled once the period closes) ---
    actual_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Actual Demand",
        hint="Realised demand for this closed period (from confirmed sales).",
    )
    is_closed = Boolean(default=False, description="Period Closed", store=True)
    error_pct = Float(
        default=0.0,
        precision=2,
        description="Error (MAPE %)",
        hint="Absolute percentage error of forecast vs. actual for this closed period.",
    )
    bias = Float(
        default=0.0,
        precision="uom__rounding",
        description="Bias",
        hint="Forecast minus actual. Positive = over-forecast.",
    )

    note = Text(description="Note")

    company = ManyToOne(
        "Company",
        related_name="demand_forecasts",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.calculate("quantity", "statistical_qty", "forecast_type")
    async def compute_is_overridden(self):
        for record in self:
            if record.forecast_type != "Statistical":
                record.is_overridden = False
                continue
            stat = record.statistical_qty or 0.0
            qty = record.quantity or 0.0
            record.is_overridden = abs(qty - stat) > 1e-9

    @Model.validate("period_start", "period_end")
    async def validate_period(self):
        if self.period_start and self.period_end and self.period_end <= self.period_start:
            raise ValidationError("Period end must be after period start.")

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity or 0) < 0:
            raise ValidationError("Forecast quantity cannot be negative.")

    # --- accuracy ---

    async def _actual_demand(self):
        """Realised confirmed sales demand within this forecast's period."""
        SaleOrderLine = get_model("SaleOrderLine")
        total = await SaleOrderLine.filter(
            product_variant=self.product_variant_id,
            order__warehouse=self.warehouse_id,
            order__state__in=["Confirmed", "Done"],
            order__date__gte=self.period_start,
            order__date__lt=self.period_end,
            display_type="Product",
        ).sum("quantity")
        return total or 0.0

    async def close_period(self):
        """Snapshot actual demand and per-period error once the period is over."""
        actual = await self._actual_demand()
        forecast = self.quantity or 0.0
        err = mape([actual], [forecast])
        await self.update(
            actual_qty=actual,
            is_closed=True,
            error_pct=round(err, 2) if err is not None else 0.0,
            bias=round(forecast - actual, 6),
        )

    async def run_close_periods(cls):
        """Cron: close every forecast whose period has fully elapsed."""
        today = date.today()
        rows = await cls.filter(is_closed=False, period_end__lte=today).all()
        for row in rows:
            await row.close_period()
        return len(rows)

    async def product_accuracy(cls, product_variant_id, warehouse_id):
        """Aggregate (MAPE %, bias) over closed forecasts for a product/warehouse.

        Surfaced on the planning grid so planners can see how trustworthy the
        signal has been. Returns (None, None) when nothing has closed yet.
        """
        rows = (
            await cls.filter(
                product_variant=product_variant_id,
                warehouse=warehouse_id,
                is_closed=True,
            )
            .order_by("period_start ASC")
            .all()
        )
        if not rows:
            return None, None
        actuals = [r.actual_qty or 0.0 for r in rows]
        forecasts = [r.quantity or 0.0 for r in rows]
        return mape(actuals, forecasts), forecast_bias(actuals, forecasts)
