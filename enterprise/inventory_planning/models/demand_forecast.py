# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise

from fullfinity.engine.base import *

from fullfinity.enterprise.inventory_planning.models.forecasting import (
    forecast_bias,
    forecast_error,
)


class DemandForecast(Model):
    """Expected future demand for a product x warehouse x bucket.

    The authoritative, planner-editable value is `quantity`. For statistically
    generated rows the raw generated number is kept separately in
    `statistical_qty` so that a manual override in `quantity` stays visible and
    is never clobbered when forecasts are re-generated.
    """

    _verbose_name = "Demand Forecast"
    _name_field = "product_variant"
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
        track=True,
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
        description="Error %",
        hint="How far the forecast missed actual sales in this closed period, as a share of "
        "actual sales. Nothing sold against any forecast is a 100% miss.",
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
        required=True,
    )

    @Model.calculate("quantity", "statistical_qty", "forecast_type")
    async def compute_is_overridden(self):
        for record in self:
            if record.forecast_type != "Statistical":
                record.is_overridden = False
                continue
            stat = record.statistical_qty
            qty = record.quantity
            record.is_overridden = abs(qty - stat) > 1e-9

    @Model.validate("period_start", "period_end")
    async def validate_period(self):
        if self.period_start and self.period_end and self.period_end <= self.period_start:
            raise ValidationError("Period end must be after period start.")

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity) < 0:
            raise ValidationError("Forecast quantity cannot be negative.")

    # --- accuracy ---

    async def _actual_demand(self):
        """Realised confirmed sales demand within this forecast's period."""
        SaleOrderLine = get_model("SaleOrderLine")
        # Elevated for the same reason as ForecastProfile._collect_history: a sum of
        # quantities, which a planner without Sales rights still measures accuracy against.
        with elevate():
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
        forecast = self.quantity
        err = forecast_error([actual], [forecast])
        await self.update(
            actual_qty=actual,
            is_closed=True,
            error_pct=round(err, 2) if err is not None else 0.0,
            bias=round(forecast - actual, 6),
        )

    async def run_close_periods(cls):
        """Cron: close every forecast whose period has fully elapsed."""
        # Each forecast is judged on its own company's day.
        rows = await cls.filter(Q(is_closed=False) & Q(period_end__lte=D("today"))).all()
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
        actuals = [r.actual_qty for r in rows]
        forecasts = [r.quantity for r in rows]
        return forecast_error(actuals, forecasts), forecast_bias(actuals, forecasts)
