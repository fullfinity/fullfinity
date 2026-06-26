from fullfinity.engine.base import *
from datetime import datetime


class SaleOrderCoupon(Model):
    """
    Links gift card coupons applied as payment to sales orders.

    Tracks which gift card coupons are used and the amount from each.
    """

    _verbose_name = "Order Coupon Payment"
    _order_by = ["created_date DESC"]

    # === Links ===
    order = ManyToOne(
        "SaleOrder",
        related_name="applied_coupons",
        required=True,
        on_delete="CASCADE",
        description="Order",
    )
    coupon = ManyToOne(
        "Coupon",
        related_name="order_applications",
        required=True,
        on_delete="RESTRICT",
        description="Gift Card",
    )

    # === Amount ===
    amount = Monetary(
        description="Amount",
        required=True,
        hint="Amount to use from this gift card",
    )

    # === Timestamps ===
    created_date = Datetime(
        description="Applied On",
        default=lambda self: datetime.now(),
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="sale_order_coupons",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
