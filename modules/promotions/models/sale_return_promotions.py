# SPDX-License-Identifier: Apache-2.0
"""Coupons earned on goods that came back.

A coupon issued for spending 500 is a reward for a sale that happened. If the customer
returns the goods, the spend that earned it did not stand — and an unused coupon still in
their hands is money the business gives away for a purchase it refunded.

Revoked, never deleted: the coupon is a record of something that was issued, and the
customer may have been told about it. It stops working and says why.
"""

from fullfinity.engine.base import *
from datetime import datetime


class SaleReturnPromotions(Model):
    """Withdraw the unused coupons a returned order earned."""

    __inherit__ = "SaleReturn"

    async def action_confirm(self):
        result = await super().action_confirm()
        await self._revoke_coupons_earned_on_returned_goods()
        return result

    async def _revoke_coupons_earned_on_returned_goods(self):
        """Revoke what this order earned, if the return leaves it below the threshold.

        A PARTIAL return may still clear the bar — someone who spent 800 against a
        500 threshold and sent back 100 keeps their reward. So the test is the same one
        that issued it, re-run against what the customer actually kept.

        An already-spent coupon is left alone. Clawing back a discount the customer has
        already had is a debt, not a revocation, and inventing one silently is worse than
        letting a small amount go.
        """
        await self.fetch_related("sale_order")
        order = self.sale_order
        if not order:
            return

        IssuedCoupon = get_model("IssuedCoupon")
        issued = await IssuedCoupon.filter(source_order=order.id, used_on__isnull=True).all()
        if not issued:
            return

        # What the customer is left holding, after everything returned against this order.
        lines = await order.discount_lines()
        returned = await _returned_value_by_line(order)
        kept = []
        for line in lines:
            line.subtotal = max(0.0, line.subtotal - returned.get(line.id, 0.0))
            if line.subtotal > 0:
                kept.append(line)

        for coupon in issued:
            await coupon.fetch_related("issued_from")
            rule = coupon.issued_from
            if not rule:
                continue
            threshold = await rule.in_currency_of(rule.earned_when_order_over, order)
            # A threshold with no rate to the order's currency cannot be re-measured, and
            # revoking on a missing rate would take back a coupon the customer still earned.
            if threshold is None or rule.earning_subtotal(kept) >= threshold:
                continue  # still earned it on what they kept
            await coupon.update(
                revoked_on=utc_now(),
                revoked_reason=t("The order that earned this coupon was returned."),
            )


async def _returned_value_by_line(order):
    """How much value has come back per order line, across every confirmed return."""
    SaleReturn = get_model("SaleReturn")
    returns = await (
        # A return is Draft until it is processed, then Done — there is no "Confirmed" (it
        # was asked for here and matched nothing).
        SaleReturn.filter(sale_order=order.id, state="Done")
        .prefetch_related("lines")
        .all()
    )
    out = {}
    for sale_return in returns:
        for line in sale_return.lines or []:
            await line.fetch_related("sale_order_line")
            if not line.sale_order_line:
                continue
            value = line.quantity * line.unit_price * (1 - line.discount / 100)
            out[line.sale_order_line.id] = out.get(line.sale_order_line.id, 0.0) + value
    return out
