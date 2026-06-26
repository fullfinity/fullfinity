from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductAttribute(Model):
    """
    Product Attribute defines characteristics like Color, Size, Material.
    Each attribute can have multiple values (e.g., Color: Red, Blue, Green).
    """

    _verbose_name = "Product Attribute"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(
        max_length=100,
        required=True,
        description="Attribute Name",
        hint="e.g., Color, Size, Material",
    )
    active = Boolean(default=True, description="Active")
    sequence = Integer(
        default=10,
        description="Sequence",
        hint="Order in which attributes are displayed",
    )
    display_type = Selection(
        choices=["Radio", "Pills", "Select", "Color"],
        default="Radio",
        max_length=20,
        description="Display Type",
        hint="How attribute values are displayed in the UI",
    )
    create_variant = Selection(
        choices=["Always", "Dynamic", "Never"],
        default="Always",
        max_length=20,
        description="Variant Creation",
        hint="Always: Create variants immediately. Dynamic: Create on-demand. Never: Don't create variants.",
    )

    # Values for this attribute (defined via OneToMany)
    values = OneToMany(
        related_model="ProductAttributeValue",
        related_name="attribute",
        description="Attribute Values",
    )

    async def get_display_name(self) -> str:
        self.display_name = self.name


class ProductAttributeValue(Model):
    """
    Specific values for a product attribute.
    e.g., For attribute "Color": Red, Blue, Green
    """

    _verbose_name = "Attribute Value"
    _order_by = ["attribute ASC", "sequence ASC", "name ASC"]

    attribute = ManyToOne(
        "ProductAttribute",
        related_name="values",
        required=True,
        description="Attribute",
        on_delete="CASCADE",
    )
    name = Char(
        max_length=100,
        required=True,
        description="Value",
        hint="e.g., Red, Large, Cotton",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )
    html_color = Char(
        max_length=20,
        description="Color Code",
        hint="HTML color code for Color-type attributes (e.g., #FF0000)",
    )
    is_custom = Boolean(
        default=False,
        description="Custom Value",
        hint="Allow customers to enter custom value",
    )

    async def get_display_name(self) -> str:
        self.display_name = self.name
        await self.fetch_related("attribute")
        self.display_name = f"{self.attribute.name}: {self.name}" if self.attribute else self.name


class ProductTemplateAttributeLine(Model):
    """
    Links a Product to the attributes it uses.
    This defines which attributes are available for a product.

    When values are modified, variants are automatically synchronized:
    - New value combinations -> new variants created
    - Removed value combinations -> variants archived (not deleted, to preserve history)
    """

    _verbose_name = "Product Attribute Line"
    _order_by = ["id ASC"]

    product = ManyToOne(
        "Product",
        related_name="attribute_lines",
        required=True,
        description="Product Template",
        on_delete="CASCADE",
    )
    attribute = ManyToOne(
        "ProductAttribute",
        related_name="product_lines",
        required=True,
        description="Attribute",
        on_delete="CASCADE",
    )
    # Which values of the attribute are available for this product
    value_ids = ManyToMany(
        "ProductAttributeValue",
        related_name="product_lines",
        through="FkProductAttrLineValue",
        description="Values",
    )

    async def get_display_name(self) -> str:
        await self.fetch_related("attribute")
        self.display_name = self.attribute.name if self.attribute else "Attribute"

    async def create(cls, records):
        """Override create to trigger variant sync after attribute line creation."""
        result = await super().create(records)

        for instance in result:
            if not getattr(instance, "_ctx", {}).get("skip_variant_sync"):
                # Only sync if this line already has values (e.g., passed inline via
                # save_related). If no values yet, wait for the subsequent update()
                # call so we don't create a spurious default variant in the interim.
                await instance.fetch_related("value_ids")
                if instance.value_ids:
                    await instance._sync_product_variants()

        return result

    async def update(cls, records, **vals):
        """Override update to trigger variant sync after value_ids changes."""
        result = await super().update(records, **vals)

        # Sync variants if value_ids was updated
        if "value_ids" in vals:
            for record in records:
                if not getattr(record, "_ctx", {}).get("skip_variant_sync"):
                    await record._sync_product_variants()

        return result

    async def delete(cls, records):
        """Override delete to trigger variant sync after attribute line removal."""
        env = env_ctx.get()
        Product = get_model("Product")

        # Collect product IDs before deletion (fetch to ensure they're hydrated).
        product_ids = []
        for r in records:
            await r.fetch_related("product")
            if r.product is not None:
                product_ids.append(r.product.id)

        # Perform deletion
        result = await super().delete(records)

        # Sync variants after deletion for each product
        for product_id in set(product_ids):
            product = await Product.filter(id=product_id).first()
            if product:
                await product._sync_variants()

        return result

    async def _sync_product_variants(self):
        """Trigger variant sync on the parent product."""
        await self.fetch_related("product")
        if self.product and self.product.has_variants:
            await self.product._sync_variants()


class FkProductAttrLineValue(Model):
    """Junction table for ProductTemplateAttributeLine <-> ProductAttributeValue"""

    line = ManyToOne(
        "ProductTemplateAttributeLine",
        related_name="line_values",
        on_delete="CASCADE",
    )
    value = ManyToOne(
        "ProductAttributeValue",
        related_name="line_value_links",
        on_delete="CASCADE",
    )
