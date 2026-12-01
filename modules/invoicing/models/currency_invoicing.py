# SPDX-License-Identifier: Apache-2.0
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
        """The most recent exchange rate per currency — ONE query for the page.

        Not a `Max()` aggregate: the wanted value is the RATE of the latest row, not the
        largest rate. So the rows are read once, newest first, and the first one seen per
        currency wins.
        """
        records = [record for record in self]
        for record in records:
            record.rate = 1.0
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        latest = {}
        for row in (
            await get_model("CurrencyRate")
            .filter(currency__in=ids)
            .order_by("date DESC")
            .all()
        ):
            latest.setdefault(row.currency_id, row.rate)
        for record in records:
            record.rate = latest.get(record.id, 1.0)

    async def compute_rates_count(self):
        """Count the number of exchange rates for this currency."""
        CurrencyRate = get_model("CurrencyRate")
        for record in self:
            count = await CurrencyRate.filter(currency=record.id).count()
            record.rates_count = count

    async def action_view_rates(self):
        """Open a view showing all exchange rates for this currency."""
        action = await get_model("WindowAction").filter(identifier="currency_rate_action").first()
        if action:
            return await get_action(
                action.id, global_filter=f"Q(currency__eq={self.id})", ctx={"default_currency": self.id}
            )
