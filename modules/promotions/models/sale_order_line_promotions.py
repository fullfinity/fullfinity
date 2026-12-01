# SPDX-License-Identifier: Apache-2.0
"""Which promotion discounted a line — the per-line half of a document discount.

A promotion reduces the ORDER, so the money shows up in the totals and the
lines are left looking untouched: on a "buy one get one" order every line reads 0.00%
off and nothing says which one was the free one. This adds the missing half — the same
quiet indicator the fulfillment column uses, saying what came off this line and why.
"""

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.template_compiler import format_monetary

from .promotion import order_product_subtotal


class SaleOrderLinePromotions(Model):
    __inherit__ = "SaleOrderLine"

    # Same payload shape as the fulfillment indicator: {status, color, uom, rows}.
    # Null on a line nothing discounted, so the column stays blank rather than growing
    # a cell on every order that has no promotions at all.
    promotion_summary = JSON(
        calculate="compute_promotion_summary",
        store=False,
        description="Promotion",
        hint="Which promotion discounted this line, and by how much.",
    )

    @Model.calculate(
        "order",
        "order__coupon_discount",
        "order__automatic_discount",
        "subtotal",
        "quantity",
        "unit_price",
        "display_type",
    )
    async def compute_promotion_summary(self):
        """Attribute each order's discounts back to the lines they came off.

        Runs on a page of lines, so everything it needs is loaded for the whole page
        first and the discounts are then allocated once per ORDER, not once per line.
        Orders carrying no discount at all — overwhelmingly the common case — are
        skipped before any of that work starts.
        """
        for record in self:
            record.promotion_summary = None

        await self.fetch_related(
            "order", "order__currency", "order__promotion", "order__lines"
        )

        # Only orders that actually lost money to a promotion are worth
        # attributing; everything else is already answered (nothing came off).
        discounted = {}
        for record in self:
            order = record.order
            if record.display_type != "Product" or not order:
                continue
            if (order.coupon_discount) <= 0 and (order.automatic_discount) <= 0:
                continue
            discounted[order.id] = order
        if not discounted:
            return

        rules_by_order = await _rules_for_orders(list(discounted.values()))

        allocations = {}  # line id -> [(rule label, amount), …]
        for order in discounted.values():
            for rule in rules_by_order.get(order.id, ()):
                for line_id, amount in (await rule.allocate_discount(order)).items():
                    if amount > 0:
                        allocations.setdefault(line_id, []).append((rule.name or rule.code, amount))

        number_format = await ambient_number_locale()
        for record in self:
            taken = allocations.get(record.id)
            if not taken:
                continue
            order = record.order
            currency = order.currency if order else None
            rounding = currency.rounding if currency else 0.01
            total = round_float(sum(amount for _, amount in taken), rounding=rounding)
            subtotal = record.subtotal
            free = subtotal > 0 and abs(total - subtotal) <= rounding
            record.promotion_summary = {
                "status": "Free" if free else "Discounted",
                "color": "green" if free else "teal",
                # Money is formatted here, not left to the widget's unit slot: that slot
                # appends a unit AFTER the figure ("136.3 USD"), while a currency has a
                # symbol whose side is its own property and a decimal count derived from its
                # rounding step, and the figure is punctuated the way the reader writes
                # numbers. `format_monetary` is the one place that knows all of it.
                "rows": [
                    {"label": label, "value": format_monetary(amount, currency, locale=number_format)}
                    for label, amount in taken
                ],
            }


async def _rules_for_orders(orders):
    """The discount rules in play for each order — the one it redeemed, plus live promotions.

    A module-level function, not a method: it takes the page's orders rather than
    running per record, and every query it makes covers the whole page.
    """
    Promotion = get_model("Promotion")

    # Live automatic promotions: one query for the page, scopes included. Live is judged on
    # each order's own company's day, the same as the order total judged it.
    promotions = await (
        Promotion.filter(trigger="Automatic", state="Active", active=True)
        .prefetch_related("products", "categories", "reward_products", "reward_categories")
        .all()
    )

    # The redeemed promotions, re-read together so their scopes load in one query too.
    redeemed_ids = {order.promotion.id for order in orders if order.promotion}
    redeemed = {}
    if redeemed_ids:
        redeemed = {
            promotion.id: promotion
            for promotion in await (
                Promotion.filter(id__in=list(redeemed_ids))
                .prefetch_related("products", "categories", "reward_products", "reward_categories")
                .all()
            )
        }

    rules_by_order = {}
    for order in orders:
        rules = []
        if order.promotion and order.promotion.id in redeemed:
            rules.append(redeemed[order.promotion.id])
        # The same test the order total used, so the indicator can never credit a
        # promotion the total did not actually apply.
        subtotal = order_product_subtotal(order)
        today = await company_today(order.company_id)
        for promotion in (p for p in promotions if p.is_live(today)):
            if await promotion.qualifies_for(order, subtotal):
                rules.append(promotion)
        rules_by_order[order.id] = rules
    return rules_by_order
