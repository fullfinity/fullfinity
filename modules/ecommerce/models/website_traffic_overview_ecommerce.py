# SPDX-License-Identifier: Apache-2.0
"""The shop on the Website app's Traffic screen: how many visits went on to start a cart, and how
many to place an order.

Read from the carts and orders the storefront already records, in the same period and for the
same site as the rest of the screen — so "visits" here is the very figure the screen shows above
it, and nothing about a shopper is tracked to produce the funnel.
"""
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.base import *
from fullfinity.engine.periods import period as reporting_period

_PLACED = ["Confirmed", "Done"]


class WebsiteTrafficOverviewEcommerce(Model):
    __inherit__ = "WebsiteTrafficOverview"

    carts_started = Integer(store=False, description="Carts Started",
                            hint="Shopping carts the storefront opened in the period.")
    orders_placed = Integer(store=False, description="Orders Placed",
                            hint="Storefront orders confirmed from carts opened in the period.")
    conversion_rate = Float(store=False, description="Visits to Orders",
                            hint="Orders placed as a share of visits.")
    _compared_figures = ("carts_started", "orders_placed", "conversion_rate")
    shop_funnel = JSON(store=False, description="From Visit to Order")

    def _shop_orders(cls, website_id, start, end):
        filter_q = Q(date__gte=start) & Q(date__lt=end) & Q(state__in=["Quote", "Sent", *_PLACED])
        # A cart belongs to the site that opened it; adding up every site means every web cart.
        return filter_q & (Q(website=website_id) if website_id else Q(website__isnull=False))

    async def _shop(cls, website_id, start, end, visits):
        Order = get_model("SaleOrder")
        carts = await Order.filter(cls._shop_orders(website_id, start, end)).count()
        orders = await Order.filter(cls._shop_orders(website_id, start, end) & Q(state__in=_PLACED)).count()
        rate = round(100 * orders / visits, 1) if visits else 0.0
        return carts, orders, rate

    async def _figures(cls, website_id, window):
        figures = await super()._figures(website_id, window)
        # The funnel reads orders; a website user who may not see orders gets the screen without it.
        if get_model("SaleOrder").probe_access("read"):
            carts, orders, rate = await cls._shop(website_id, window.start, window.end, figures["visits"])
        else:
            carts, orders, rate = 0, 0, 0.0
        figures.update({"carts_started": carts, "orders_placed": orders, "conversion_rate": rate})
        return figures

    async def _compute(cls, website_id, period):
        figures = await super()._compute(website_id, period)
        count = t("Count")
        visits, carts, orders = figures["visits"], figures["carts_started"], figures["orders_placed"]
        figures["shop_funnel"] = [
            {"step": t("Visits"), count: visits},
            {"step": t("Carts Started"), count: carts},
            {"step": t("Orders Placed"), count: orders},
        ] if (visits or carts) and get_model("SaleOrder").probe_access("read") else None
        return figures

    async def action_view_shop_orders(self):
        """The storefront orders the funnel's last step counted."""
        website_id = await self._website_id()
        window = await reporting_period(self.period or "Last 30 Days", await self._today(website_id))
        start, end = window.start, window.end
        site = f"Q(website={int(website_id)})" if website_id else "Q(website__isnull=False)"
        return await get_action(identifier="sale_order_action", global_filter=(
            f"{site} & Q(state__in={_PLACED!r}) & Q(date__gte={start.isoformat()!r})"
            f" & Q(date__lt={end.isoformat()!r})"))
