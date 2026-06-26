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
    )
    slug = Char(
        max_length=255,
        required=True,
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
    )
    meta_description = Text(
        description="Meta Description",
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
        calculate="compute_product_count",
        store=False,
    )
    full_path = Char(
        max_length=500,
        description="Full Path",
        calculate="compute_full_path",
        store=True,
    )

    async def create(cls, records):
        for record in records:
            if record.get("name") and not record.get("slug"):
                record["slug"] = _slugify(record["name"])
        return await super().create(records)

    @Model.ui_effect("name")
    async def on_name_change(self):
        if self.name and not self.slug:
            self.slug = _slugify(self.name)

    @Model.calculate("products")
    async def compute_product_count(self):
        for record in self:
            FkEcommerceCategoryProduct = get_model("FkEcommerceCategoryProduct")
            count = await FkEcommerceCategoryProduct.filter(ecommerce_category=record.id).count()
            record.product_count = count

    @Model.calculate("parent", "parent__full_path", "slug")
    async def compute_full_path(self):
        for record in self:
            if record.parent:
                await record.fetch_related("parent")
                record.full_path = f"{record.parent.full_path}/{record.slug}"
            else:
                record.full_path = record.slug
