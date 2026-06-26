import re
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


def _slugify(text):
    """Convert text to URL-friendly slug."""
    slug = text.lower().strip()
    slug = re.sub(r"[^\w\s-]", "", slug)
    slug = re.sub(r"[\s_]+", "-", slug)
    slug = re.sub(r"-+", "-", slug)
    return slug.strip("-")


class ProductEcommerceImage(Model):
    """Additional product images for the website."""

    _verbose_name = "Product Ecommerce Image"
    _order_by = ["sequence ASC"]

    product = ManyToOne(
        "Product",
        related_name="ecommerce_image_links",
        required=True,
        on_delete="CASCADE",
    )
    image = File(
        description="Image",
        required=True,
        public=True,
    )
    alt_text = Char(
        max_length=255,
        description="Alt Text",
    )
    sequence = Integer(
        default=10,
        description="Display Order",
    )


class ProductEcommerce(Model):
    """Extends Product with ecommerce/website-specific fields."""

    __inherit__ = "Product"

    # Publishing
    website_published = Boolean(
        default=False,
        description="Published on Website",
        hint="Make this product visible in the online shop",
    )
    website_sequence = Integer(
        default=10,
        description="Website Display Order",
    )

    # Website content
    website_description = Text(
        description="Website Description",
        hint="Rich description shown on the product page (supports HTML)",
    )
    website_short_description = Char(
        max_length=500,
        description="Short Description",
        hint="Brief summary shown in product listings",
    )
    website_slug = Char(
        max_length=255,
        description="URL Slug",
        hint="URL-friendly product name, e.g., 'blue-widget'",
    )

    # Additional images
    additional_images = OneToMany(
        "ProductEcommerceImage",
        related_name="product",
        description="Additional Images",
    )

    # Flags
    is_featured = Boolean(
        default=False,
        description="Featured Product",
        hint="Show in featured product sections",
    )
    is_new = Boolean(
        default=False,
        description="New Arrival",
    )
    is_bestseller = Boolean(
        default=False,
        description="Bestseller",
    )

    # Website SEO
    website_meta_title = Char(
        max_length=255,
        description="Meta Title",
    )
    website_meta_description = Text(
        description="Meta Description",
    )

    # Ecommerce categories
    ecommerce_categories = ManyToMany(
        "EcommerceCategory",
        through="FkEcommerceCategoryProduct",
        related_name="products",
        description="Shop Categories",
    )

    # Review stats (computed)
    avg_rating = Float(
        description="Average Rating",
        calculate="compute_review_stats",
        store=True,
    )
    review_count = Integer(
        description="Review Count",
        calculate="compute_review_stats",
        store=True,
    )

    async def create(cls, records):
        for record in records:
            if record.get("name") and not record.get("website_slug"):
                record["website_slug"] = await cls._unique_slug(_slugify(record["name"]))
        return await super().create(records)

    async def update(cls, records, **vals):
        if "name" in vals and "website_slug" not in vals:
            for record in records:
                if not record.website_slug:
                    vals["website_slug"] = await cls._unique_slug(_slugify(vals["name"]))
        return await super().update(records, **vals)

    async def _unique_slug(cls, base_slug):
        """Ensure slug is unique, appending -2, -3, etc. if needed."""
        slug = base_slug
        counter = 1
        while True:
            existing = await cls.filter(website_slug=slug).first()
            if not existing:
                return slug
            counter += 1
            slug = f"{base_slug}-{counter}"

    @Model.calculate()
    async def compute_review_stats(self):
        for record in self:
            env = env_ctx.get()
            ProductReview = get_model("ProductReview")
            reviews = await ProductReview.filter(
                product=record.id,
                state="Published",
            ).all()
            record.review_count = len(reviews)
            if reviews:
                record.avg_rating = round(sum(r.rating for r in reviews) / len(reviews), 1)
            else:
                record.avg_rating = 0.0
