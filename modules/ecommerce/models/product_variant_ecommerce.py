# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductVariantEcommerce(Model):
    """Extends ProductVariant with ecommerce fields."""

    __inherit__ = "ProductVariant"

    # Variant-specific ecommerce fields (stored on variant)
    website_available = Boolean(
        default=True,
        description="Available Online",
        hint="Set to false to hide this specific variant on the website",
    )
    # Widens the product's policy for THIS variant; it never narrows it. Stock is held per
    # variant, so a shop may want to backorder the size that sold out without opening
    # pre-order on the rest — but the product-level switch is what a shop reaches for first,
    # and repeating it per variant was the complaint.
    #
    # Deliberately NOT the "blank = inherit the product's" shape the lead time uses: a
    # `Boolean` is never nullable here (see `engine/fields.py` — a NULL boolean is a third
    # state the type does not have, and it was removed on purpose), so an unticked box
    # cannot mean "unset". Resolving the pair by OR needs no third state, and leaves the
    # unticked box meaning exactly what it looks like: this variant adds nothing.
    #
    # The one case it cannot express is a product that allows pre-order with a single
    # variant opted OUT. That needs a tri-state Selection here rather than a checkbox.
    allow_preorder = Boolean(
        default=False,
        description="Allow Pre-order",
        hint="Let customers add THIS variant to the cart when it is out of stock, even if "
        "the product does not allow it generally.",
    )

    effective_allow_preorder = Boolean(
        default=False,
        description="Allow Pre-order",
        calculate="compute_effective_allow_preorder",
        store=False,
        hint="The policy actually applied: the product's, widened by this variant's.",
    )

    async def _resolve_allow_preorder(self):
        """The ONE definition of the rule: the product's policy, widened by this variant's.

        Both the computed field and single-record callers go through here, so the rule cannot
        be restated — and drift — at a call site.
        """
        if self.allow_preorder:
            return True
        await self.fetch_related("product")
        return bool(self.product.allow_preorder) if self.product else False

    @Model.calculate("allow_preorder", "product__allow_preorder")
    async def compute_effective_allow_preorder(self):
        for record in self:
            record.effective_allow_preorder = await record._resolve_allow_preorder()

    async def storefront_refusal(self):
        """Why the online store must not sell this variant, or None when it may.

        The ONE answer every storefront door asks — add to cart, the configurator's add,
        move from the wishlist — so a door added later cannot forget a condition. They are
        exactly the conditions the catalogue lists products by: an id the shop never shows
        (an unpublished, archived or not-for-sale product) is not orderable by typing it
        into a request either. Stock is a separate question (`check_cart_availability`),
        because it depends on the quantity.
        """
        await self.fetch_related("product")
        product = self.product
        if (
            not self.active
            or not self.website_available
            or product is None
            or not product.active
            or not product.website_published
            or not product.sale_allowed
        ):
            return t("This product is not available for purchase.")
        return None

    async def check_cart_availability(self, requested_qty):
        """Add-to-cart availability hook. Base ecommerce is stock-agnostic
        (digital goods), so it imposes no quantity limit and returns None to
        allow. The `ecommerce_inventory` bridge overrides this to enforce
        `qty_available` when inventory is installed. Return None to allow, or a
        user-facing error message string to block the add."""
        return None

    async def get_shop_stock(self):
        """Storefront stock-display hook. Base ecommerce is stock-agnostic
        (digital goods), so it returns None — no quantity is shown. The
        `ecommerce_inventory` bridge overrides this to return the available
        quantity when inventory is installed and stock management is enabled.
        Returns an int quantity, or None when stock isn't tracked."""
        return None

    # Related fields from product template (editable, writes back to template)
    website_published = Boolean(
        description="Published on Website",
        related_field="product__website_published",
        store=False,
        readonly=False,
    )
    is_featured = Boolean(
        description="Featured Product",
        related_field="product__is_featured",
        store=False,
        readonly=False,
    )
    is_new = Boolean(
        description="New Arrival",
        related_field="product__is_new",
        store=False,
        readonly=False,
    )
    is_bestseller = Boolean(
        description="Bestseller",
        related_field="product__is_bestseller",
        store=False,
        readonly=False,
    )
    website_slug = Char(
        max_length=255,
        description="URL Slug",
        related_field="product__website_slug",
        store=False,
        readonly=False,
    )
    website_sequence = Integer(
        description="Website Display Order",
        related_field="product__website_sequence",
        store=False,
        readonly=False,
    )
    ecommerce_categories = ManyToMany(
        "EcommerceCategory",
        related_name="product_variants_ecommerce",
        description="Shop Categories",
        related_field="product__ecommerce_categories",
        store=False,
        readonly=False,
    )
    website_short_description = Char(
        max_length=500,
        description="Short Description",
        related_field="product__website_short_description",
        store=False,
        readonly=False,
    )
    website_description = Text(
        description="Website Description",
        related_field="product__website_description",
        store=False,
        readonly=False,
    )
    website_meta_title = Char(
        max_length=255,
        description="Meta Title",
        related_field="product__website_meta_title",
        store=False,
        readonly=False,
    )
    website_meta_description = Text(
        description="Meta Description",
        related_field="product__website_meta_description",
        store=False,
        readonly=False,
    )
    website_meta_keywords = Char(
        max_length=255,
        description="Meta Keywords",
        hint="Comma-separated keywords (legacy; minor SEO value).",
        related_field="product__website_meta_keywords",
        store=False,
        readonly=False,
    )
    website_og_image = File(
        description="Social Share Image",
        public=True,
        hint="Image shown when this product is shared on social media. Falls back to the product image.",
        related_field="product__website_og_image",
        store=False,
        readonly=False,
    )
    website_seo_noindex = Boolean(
        default=False,
        description="Hide from Search Engines",
        hint="Keep this product page out of search results. It stays reachable by direct link.",
        related_field="product__website_seo_noindex",
        store=False,
        readonly=False,
    )
    additional_images = OneToMany(
        "ProductEcommerceImage",
        related_name="product",
        description="Additional Images",
        related_field="product__additional_images",
        store=False,
        readonly=False,
        clone=True,
    )

    # A variant's price is its product's base plus its attribute values' surcharges, and
    # whether it counts towards the card range depends on it being sellable at all — so
    # these four are what move a materialised catalogue price on this model.
    _CATALOG_PRICE_FIELDS = frozenset(
        {"active", "website_available", "attribute_values", "product"}
    )

    async def _reindex(cls, records):
        CatalogPrice = get_model("CatalogPrice")
        seen = set()
        for record in records:
            product_id = record.product_id
            if product_id and product_id not in seen:
                seen.add(product_id)
                product = await get_model("Product").filter(id=product_id).first()
                if product is not None:
                    await CatalogPrice.refresh_product(product)

    async def create(cls, records):
        result = await super().create(records)
        await cls._reindex(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if cls._CATALOG_PRICE_FIELDS & set(vals):
            await cls._reindex(records)
        return result

    async def delete(cls, records):
        # Capture the owning products before the rows go — afterwards there is nothing
        # left to read the product from, and the remaining variants' range has changed.
        products = []
        for record in records:
            product_id = record.product_id
            if product_id:
                product = await get_model("Product").filter(id=product_id).first()
                if product is not None:
                    products.append(product)
        result = await super().delete(records)

        CatalogPrice = get_model("CatalogPrice")
        Product = get_model("Product")
        for product in products:
            # Deleting a product's LAST variant takes the (now variant-less) template with
            # it, so the template captured above may no longer exist by the time we get
            # here. Its index rows went with it on CASCADE — reindexing would write a row
            # against a product that is gone, which the FK check rejects outright.
            if await Product.filter(id=product.id).include_archived().first() is None:
                continue
            await CatalogPrice.refresh_product(product)
        return result
