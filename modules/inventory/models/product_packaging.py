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

    # Quantity per package
    qty = Float(
        default=1.0,
        precision=3,
        required=True,
        description="Quantity",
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

    # Usage context
    sales = Boolean(
        default=True,
        description="Sales",
        hint="Can be used on sales orders",
    )
    purchase = Boolean(
        default=True,
        description="Purchase",
        hint="Can be used on purchase orders",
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

    async def get_product_qty(self, package_qty=1):
        """
        Calculate product quantity from number of packages.

        Args:
            package_qty: Number of packages

        Returns:
            Total product quantity
        """
        return (self.qty or 1) * package_qty
