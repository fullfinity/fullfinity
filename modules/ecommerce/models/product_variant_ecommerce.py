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
    allow_preorder = Boolean(
        default=False,
        description="Allow Pre-order",
        hint="Allow adding to cart even when out of stock",
    )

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
    additional_images = OneToMany(
        "ProductEcommerceImage",
        related_name="product",
        description="Additional Images",
        related_field="product__additional_images",
        store=False,
        readonly=False,
    )
