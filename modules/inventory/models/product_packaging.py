# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductPackaging(Model):
    """
    Product packaging defines different ways a product can be packaged for
    sale or purchase (e.g., "Box of 12", "Carton of 48", "Pallet of 480").

    This is different from Package (which tracks physical containers in the warehouse).
    ProductPackaging defines logical groupings for sales/purchase units.
    """

    _verbose_name = "Product Packaging"
    _order_by = ["sequence ASC", "qty ASC"]

    name = Char(
        max_length=255,
        required=True,
        description="Packaging",
        hint="e.g., Box, Carton, Pallet",
    )
    active = Boolean(default=True, description="Active")
    sequence = Integer(default=10, description="Sequence")

    # Link to product (template level - applies to all variants)
    product = ManyToOne(
        "Product",
        related_name="packagings",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )

    # Whether the product has variants at all, surfaced on the row so the grid can mark
    # the variant cell inapplicable — most products have none, and a blank picker there
    # reads as an entry someone forgot rather than one that cannot exist.
    product_has_variants = Boolean(
        default=False,
        description="Product Has Variants",
        related_field="product__has_variants",
        store=False,
        readonly=True,
    )

    # Optional narrowing to one variant. Pack quantities are usually the same across
    # variants ("a case is 12"), so the template level is the common case — but a
    # barcode identifies exactly one sellable unit, so a case of Red/M and a case of
    # Blue/L cannot share one. Set the variant when this pack level carries its own.
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="variant_packagings",
        description="Variant",
        on_delete="CASCADE",
        hint="Leave blank to apply to every variant. Set it when this packaging has its own barcode.",
        filter="Q(product=product)",
    )

    # The unit a pack level counts in is always the product's own. Surfaced here rather
    # than reached through `product` because dynamic precision resolves ONE hop, and this
    # is the hop `qty` needs: a pack has to round the way its product's unit rounds — a
    # unit sold whole has no 12.5-piece case.
    uom = ManyToOne(
        "UoM",
        related_name="product_packagings",
        description="Unit",
        related_field="product__uom",
        store=False,
        on_delete="SET NULL",
        readonly=True,
        filter="Q(category=product_uom_category)",
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="product_packagings_product_uom_cat",
        description="Product UoM Category",
        related_field="product__uom__category",
        store=False,
        on_delete="SET NULL",
    )

    # Quantity per package
    qty = Float(
        default=1.0,
        precision="uom__rounding",
        required=True,
        description="Quantity",
        suffix_field="uom",
        hint="Number of units in this packaging",
    )

    # Barcode for scanning
    barcode = Char(
        max_length=255,
        unique=True,
        description="Barcode",
        hint="Unique barcode for this packaging (e.g., EAN-14 for boxes)",
    )

    # Physical package type (links to warehouse Package system)
    package_type = ManyToOne(
        "PackageType",
        related_name="product_packagings",
        description="Package Type",
        on_delete="SET NULL",
        hint="Physical package type for shipping calculations",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="product_packagings",
        description="Company",
        on_delete="CASCADE",
    )

    async def find_by_barcode(cls, barcode):
        """
        Find packaging by barcode.

        Args:
            barcode: Barcode string to search

        Returns:
            ProductPackaging or None
        """
        if not barcode:
            return None
        return await cls.filter(barcode=barcode, active=True).first()

    @Model.validate("product", "product_variant")
    async def validate_variant_belongs_to_product(self):
        """A variant-specific pack level must belong to its own product."""
        if not self.product_variant_id:
            return
        await self.fetch_related("product_variant")
        if self.product_variant.product_id != self.product_id:
            raise ValidationError(
                t("Packaging '{name}' names a variant of a different product.", name=self.name)
            )

    async def resolve_variant(self):
        """The single variant this packaging identifies, or None when it's ambiguous.

        A barcode scan has to land on one variant. An explicit variant answers that
        outright; a template-level packaging only answers it when the product has a
        single variant. Anything else is genuinely ambiguous — the caller decides
        whether to ask for a variant scan or match by product.
        """
        if self.product_variant_id:
            await self.fetch_related("product_variant")
            return self.product_variant
        variants = await get_model("ProductVariant").filter(product=self.product_id, active=True).all()
        return variants[0] if len(variants) == 1 else None

    async def get_product_qty(self, package_qty=1):
        """
        Calculate product quantity from number of packages.

        Args:
            package_qty: Number of packages

        Returns:
            Total product quantity
        """
        return (self.qty or 1) * package_qty
