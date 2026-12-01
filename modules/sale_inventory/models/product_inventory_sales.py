# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductSaleInventory(Model):
    """Extension of Product to add the delivery lead time promised for it."""

    __inherit__ = "Product"

    # === Sales Lead Times ===
    # The product's promise, and the one most businesses set. Variants override it below
    # when a particular finish or size genuinely ships slower; blank on a variant inherits
    # this. Without a level here the setting had to be repeated on every variant, and a
    # product whose variants were never opened promised same-day delivery.
    customer_lead_time = Integer(
        default=0,
        description="Customer Lead Time (Days)",
        hint="Days from order confirmation to delivery. Drives the Commitment Date on "
        "quotations — the longest lead time across the order's lines wins.",
    )


class ProductInventorySales(Model):
    """Extension of ProductVariant to add delivery lead time."""

    __inherit__ = "ProductVariant"

    # === Sales Lead Times ===
    # A per-variant OVERRIDE, not a proxy of the product's value: the sale order line names
    # a variant, so a finish or size that genuinely ships slower can say so without
    # splitting the product.
    #
    # Blank = inherit the product's. It is deliberately NOT a `related_field`: that would
    # write through to the template, so setting the lead time on one variant would silently
    # change every other variant of the product. Same shape as the manufacturing lead time.
    #
    # No `default` on purpose — a default of 0 is indistinguishable from "deliberately
    # immediate", which is what made an untouched variant promise same-day delivery.
    customer_lead_time = Integer(
        nullable=True,
        description="Customer Lead Time (Days)",
        hint="Days from order confirmation to delivery for THIS variant. "
        "Leave blank to use the product's lead time.",
    )

    effective_customer_lead_time = Integer(
        default=0,
        description="Customer Lead Time (Days)",
        calculate="compute_effective_customer_lead_time",
        store=False,
        hint="The lead time actually promised: this variant's, or the product's when blank.",
    )

    async def _resolve_customer_lead_time(self):
        """The ONE definition of the override rule: this variant's answer, else the product's.

        Both the computed field and single-record callers go through here, so the rule cannot
        be restated — and drift — at a call site.
        """
        if self.customer_lead_time is not None:
            return self.customer_lead_time
        await self.fetch_related("product")
        return (self.product.customer_lead_time) if self.product else 0

    @Model.calculate("customer_lead_time", "product__customer_lead_time")
    async def compute_effective_customer_lead_time(self):
        for record in self:
            record.effective_customer_lead_time = await record._resolve_customer_lead_time()
