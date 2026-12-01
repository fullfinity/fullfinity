# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ._helpers import slugify


class FkEcommerceCategoryProduct(Model):
    """Junction table for EcommerceCategory <-> Product M2M."""

    _verbose_name = "Ecommerce Category Product Link"

    ecommerce_category = ManyToOne(
        "EcommerceCategory",
        related_name="product_links",
        required=True,
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="ecommerce_category_links",
        required=True,
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Display Order",
    )


class EcommerceCategory(Model):
    _verbose_name = "Ecommerce Category"
    _name_field = "name"
    _order_by = ["sequence ASC", "name ASC"]

    # Identity
    name = Char(
        max_length=255,
        required=True,
        description="Category Name",
        translate=True,
    )
    slug = Char(
        max_length=255,
        required=True,
        calculate="compute_slug",
        store=True,
        readonly=False,
        description="URL Slug",
        hint="URL-friendly identifier, e.g., 'mens-clothing'",
    )
    active = Boolean(
        default=True,
        description="Active",
    )
    published = Boolean(
        default=True,
        description="Published",
        hint="Show on website",
    )

    # Hierarchy
    parent = ManyToOne(
        "EcommerceCategory",
        related_name="children",
        description="Parent Category",
        on_delete="SET NULL",
    )

    # Display
    description = Text(
        description="Description",
        hint="Shown on category page",
        translate=True,
    )
    image = File(
        description="Category Image",
        public=True,
    )
    icon = Char(
        max_length=100,
        description="Icon",
        hint="Bootstrap icon class, e.g., bi-phone",
    )
    sequence = Integer(
        default=10,
        description="Display Order",
    )
    featured = Boolean(
        default=False,
        description="Featured",
        hint="Show in featured category sections",
    )

    # SEO
    meta_title = Char(
        max_length=255,
        description="Meta Title",
        hint="Title in browser tabs, search results and social shares; the site name is added after it. "
             "Falls back to the category name when empty.",
        translate=True,
    )
    meta_description = Text(
        description="Meta Description",
        hint="Search-result and social-share description. Falls back to the category description.",
        translate=True,
    )
    meta_keywords = Char(
        max_length=255,
        description="Meta Keywords",
        hint="Comma-separated keywords (legacy; minor SEO value).",
    )
    og_image = File(
        description="Social Share Image",
        public=True,
        hint="Image shown when this category is shared on social media. Falls back to the category image.",
    )
    seo_noindex = Boolean(
        default=False,
        description="Hide from Search Engines",
        hint="Keep this category page out of search results. It stays reachable by direct link.",
    )

    # Website scope
    website = ManyToOne(
        "Website",
        related_name="ecommerce_categories",
        description="Website",
        on_delete="CASCADE",
    )

    # Products
    products = ManyToMany(
        "Product",
        through="FkEcommerceCategoryProduct",
        related_name="ecommerce_categories",
        description="Products",
    )

    # Computed
    product_count = Integer(
        description="Product Count",
        aggregate=Count("products"),
        store=False,
    )
    full_path = Char(
        max_length=500,
        description="Full Path",
        calculate="compute_full_path",
        store=True,
    )

    def shown_on(cls, website_id) -> Q:
        """The categories a website's shop shows: its own and every SHARED one.

        A blank Website means "every website" — the same rule as all shared master data.
        The one answer for the sidebar, the category page, the category grid and the
        translation sweep. They used to disagree: the grid listed a blank-website category
        while the sidebar hid it and its own page answered 404.
        """
        return Q(website=website_id) | Q(website__isnull=True)

    @Model.calculate("name")
    async def compute_slug(self):
        """The address starts from the name; once it has one, renaming never moves it."""
        for record in self:
            record.slug = record.slug or slugify(record.name)

    @Model.calculate("parent", "parent__full_path", "slug")
    async def compute_full_path(self):
        for record in self:
            if record.parent:
                record.full_path = f"{record.parent.full_path}/{record.slug}"
            else:
                record.full_path = record.slug
