# SPDX-License-Identifier: Apache-2.0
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
        translate=True,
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
    default_create_variant = Selection(
        choices=["Always", "Dynamic", "Never"],
        default="Always",
        max_length=20,
        description="Default Variant Creation",
        hint=(
            (
                "Default mode applied to a product's attribute line when it first uses this attribute — each product can override it.\n"
                "Always: variants generated up front.\n"
                "Dynamic: created on demand.\n"
                "Never: values ride on the order line, no variants."
            )
        ),
    )

    # Values for this attribute (defined via OneToMany)
    values = OneToMany(
        related_model="ProductAttributeValue",
        related_name="attribute",
        description="Attribute Values",
        clone=True,
    )

    async def get_display_name(self) -> str:
        for record in self:
            record.display_name = record.name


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
        translate=True,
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
    price_extra = Monetary(
        default=0.0,
        description="Extra Price",
        hint="Surcharge added to the product price when this value is selected",
        currency_field="currency",
    )
    # The surcharge is a price, so it needs a currency to render as one. Attribute values
    # are shared master data with no parent document to inherit from, so this mirrors
    # Product.currency — the same field, the same company-currency default.
    currency = ManyToOne(
        "Currency",
        related_name="product_attribute_values",
        description="Currency",
        on_delete="SET NULL",
        default=lambda self: get_user_company_currency(self),
    )

    async def extend_name(cls, base_name, value_ids, custom_values=None):
        """`base_name` with the LINE-CARRIED choices named after it.

        Never-mode values and the text typed for a custom one exist only on the document
        line — a variant's display name cannot carry them, because they do not define a
        variant. So every document that offers them has to say so itself, and they must all
        say it the same way: an order line, a POS line and anything added later read as one
        product, not three dialects.

        Only the values passed in are named — the caller passes the ones the variant does
        NOT already carry, since a variant's own display name already parenthesises those
        and naming the whole selection printed them twice.

        The variant's values sit in a trailing `(...)` group, so this extends that group
        rather than opening a second: `(Walnut, Gift Wrap : Gift Box)`, never
        `(Walnut) (Gift Wrap : Gift Box)`.
        """
        ids = [v.id if hasattr(v, "id") else v for v in (value_ids or [])]
        if not ids:
            return base_name
        custom = dict(custom_values or {})
        # Read as whole records: `fetch_related` on the owning line hands back partials, and
        # `is_custom` decides whether the typed text replaces the option's own name.
        values = await cls.filter(id__in=ids).prefetch_related("attribute").all()
        parts = []
        for value in values:
            label = value.attribute.name if value.attribute else ""
            typed = custom.get(str(value.id)) if value.is_custom else None
            parts.append(f"{label} : {typed or value.name}")
        if not parts:
            return base_name
        joined = ", ".join(parts)
        if base_name.endswith(")"):
            return f"{base_name[:-1]}, {joined})"
        return f"{base_name} ({joined})"

    async def surcharge_of(cls, value_ids):
        """What the given line-carried values add to a unit price.

        Variant-defining surcharges are NOT summed by any caller: they are already inside
        the variant's own list price, and adding them again double-counts. Callers pass the
        Never-mode values only.
        """
        ids = [v.id if hasattr(v, "id") else v for v in (value_ids or [])]
        if not ids:
            return 0.0
        values = await cls.filter(id__in=ids).all()
        return sum(v.price_extra for v in values)

    async def get_display_name(self) -> str:
        for record in self:
            await record.fetch_related("attribute")
            record.display_name = f"{record.attribute.name}: {record.name}" if record.attribute else record.name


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
        searchable=True,
    )
    attribute = ManyToOne(
        "ProductAttribute",
        related_name="product_lines",
        required=True,
        description="Attribute",
        on_delete="CASCADE",
        searchable=True,
    )
    # Which values of the attribute are available for this product
    value_ids = ManyToMany(
        "ProductAttributeValue",
        related_name="product_lines",
        through="FkProductAttrLineValue",
        description="Values",
        filter="Q(attribute=attribute)",
    )
    # How this product treats the attribute's values. Lives on the line (not the global
    # attribute) so a change re-syncs exactly ONE product — bounded blast radius, and an
    # import row can only reshape the product it targets. Starts from the attribute's
    # default_create_variant (`compute_create_variant`), and the line owns it from there.
    create_variant = Selection(
        choices=["Always", "Dynamic", "Never"],
        calculate="compute_create_variant",
        store=True,
        readonly=False,
        max_length=20,
        description="Variant Creation",
        hint=(
            (
                "Always: variants generated up front.\n"
                "Dynamic: created on demand at selection time.\n"
                "Never: values ride on the order line, no variants."
            )
        ),
    )

    async def get_display_name(self) -> str:
        for record in self:
            await record.fetch_related("attribute")
            record.display_name = record.attribute.name if record.attribute else "Attribute"

    @Model.calculate("attribute")
    async def compute_create_variant(self):
        """Seed the variant-creation mode from the attribute.

        The mode is per-product — the line owns it once set — but its STARTING value belongs
        to the attribute. It used to be seeded twice: by a form effect, and in `create()`
        only when the key was absent — which the form never left it, since the field's own
        default put a value in the payload. An attribute configured Dynamic or Never
        produced a line that said Always. One derivation now, on every path; a value the
        caller gives stands, and only a change of attribute seeds it again.
        """
        await self.fetch_related("attribute")
        for line in self:
            line.create_variant = (
                line.attribute.default_create_variant
                if line.attribute and line.attribute.default_create_variant
                else line.create_variant or "Always"
            )

    async def create(cls, records):
        """Override create to trigger variant sync after attribute line creation."""
        result = await super().create(records)

        for instance in result:
            if not instance.ctx.get("skip_variant_sync"):
                # Only sync if this line already has values (e.g., passed inline via
                # save_related). If no values yet, wait for the subsequent update()
                # call so we don't create a spurious default variant in the interim.
                await instance.fetch_related("value_ids")
                if instance.value_ids:
                    await instance._sync_product_variants()

        return result

    async def update(cls, records, **vals):
        """Override update to trigger variant sync after value or mode changes."""
        result = await super().update(records, **vals)

        # Re-sync when the values OR the variant-creation mode changed. A mode flip
        # (e.g. Dynamic/Never → Always) reshapes which combinations must be materialized,
        # so it re-syncs this one product — the reason the mode lives on the line.
        if "value_ids" in vals or "create_variant" in vals:
            for record in records:
                if not record.ctx.get("skip_variant_sync"):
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
