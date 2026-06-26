from fullfinity.engine.base import *


class CurrencyInvoicing(Model):
    """Extends Currency with exchange rate fields from invoicing."""

    __inherit__ = "Currency"

    rate = Float(
        description="Current Exchange Rate",
        calculate="compute_rate",
        store=False,
        precision=10,
        hint="Current rate from the rates table (1 unit = X company currency units)",
    )

    rates_count = Integer(
        description="Rates Count",
        calculate="compute_rates_count",
        store=False,
    )

    @Model.calculate()
    async def compute_rate(self):
        """Get the most recent exchange rate from CurrencyRate table."""
        for record in self:
            CurrencyRate = get_model("CurrencyRate")
            latest_rate = await CurrencyRate.filter(currency=record.id).order_by("date DESC").first()
            record.rate = latest_rate.rate if latest_rate else 1.0

    async def compute_rates_count(self):
        """Count the number of exchange rates for this currency."""
        CurrencyRate = get_model("CurrencyRate")
        count = await CurrencyRate.filter(currency=self.id).count()
        self.rates_count = count

    async def action_view_rates(self):
        """Open a view showing all exchange rates for this currency."""
        action = await get_model("WindowAction").filter(identifier="currency_rate_action").first()
        if action:
            return await get_action(
                action.id, global_filter=f"Q(currency__eq={self.id})", ctx={"default_currency": self.id}
            )
