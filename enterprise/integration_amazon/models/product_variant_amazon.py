# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Amazon selling state on the product itself.

The product variant (the sellable unit, with the SKU) is where a seller manages "how
this product sells on Amazon": whether to list it, an optional Amazon-specific price, and
— for products without a barcode — the ASIN to match. The listing's live state (listed /
needs an id / rejected) is stored here too, so the product list can show it as a column
and the 'needs attention' filter is a plain query. The order/contact id mapping lives on
the generic IntegrationMapper; only product-facing state lives here.
"""

from fullfinity.engine.base import *

_MODULE = "integration_amazon"

# Readable listing states (shown verbatim as a Badge — never snake_case).
AMAZON_STATES = ["Not Listed", "Listed", "Needs ID", "Error", "Inactive"]


class ProductVariantAmazon(Model):
    __inherit__ = "ProductVariant"

    # --- the seller's intent (editable) ----------------------------------------
    amazon_publish = Boolean(
        default=False,
        description="Sell on Amazon",
        hint="List this product on Amazon and keep its stock in sync.",
    )
    amazon_price = Monetary(
        default=0.0,
        currency_field="currency",
        description="Amazon price",
        hint="Optional. The price this lists at on Amazon. Leave blank (0) to use your "
        "price list / sale price.",
    )
    amazon_asin = Char(
        max_length=20,
        description="ASIN",
        hint="For a product without a barcode, paste the Amazon ASIN to match an existing "
        "listing. Filled in automatically once the product is listed.",
    )

    # --- the listing's live state (written by the sync; read-only to the user) --
    amazon_state = Selection(
        choices=AMAZON_STATES,
        default="Not Listed",
        description="Amazon",
        hint="Whether this product is live on Amazon.",
    )
    amazon_fulfillment = Selection(
        choices=["FBM", "FBA"],
        default="FBM",
        description="Fulfillment",
        hint="FBM: you ship it (stock is synced).\nFBA: Amazon ships it (stock is Amazon-managed).",
    )
    amazon_issue = Text(
        description="Amazon issue",
        hint="The reason a listing needs attention — Amazon's own message, verbatim.",
    )
    amazon_synced_qty = Float(
        default=0.0,
        description="Last synced quantity",
        precision="uom__rounding",
        suffix_field="uom",
    )
    amazon_last_synced = Datetime(description="Last synced on Amazon")
    # The resolved Amazon product type, cached after first publish so re-syncs don't
    # re-resolve it. Internal — not shown to the user.
    amazon_product_type = Char(max_length=100, description="Amazon product type")

    async def publish_to_amazon(self):
        """Publish (or re-publish) this product as an Amazon listing — the product
        form's 'Publish to Amazon' button. Flags the product to sell and pushes it now;
        the result (listed, needs an id, or a rejection reason) lands on the record."""
        integration = await get_model("Integration").filter(identifier=_MODULE).first()
        if not integration:
            raise UserError(t("The Amazon integration isn't installed."))
        if not integration.enabled:
            raise UserError(
                t("Connect and enable Amazon in Integrations before publishing products.")
            )
        await self.update(amazon_publish=True)
        await integration.publish_variant(self)

    async def unpublish_from_amazon(self):
        """Stop selling this product on Amazon: clear the flag so syncs skip it. (The
        listing itself is deactivated on Amazon separately by the seller — we don't
        silently delete a live listing.)"""
        await self.update(amazon_publish=False, amazon_state="Inactive")
