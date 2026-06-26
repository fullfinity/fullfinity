from fullfinity.engine.base import *


class PackageType(Model):
    """
    Package types define reusable package configurations (box sizes, pallets, etc).
    """

    _verbose_name = "Package Type"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(
        max_length=255,
        required=True,
        description="Package Type",
    )
    active = Boolean(default=True, description="Active")
    sequence = Integer(default=10, description="Sequence")
    barcode = Char(max_length=255, unique=True, description="Barcode")

    # Dimensions (for shipping calculations)
    length = Float(default=0, precision=2, description="Length")
    width = Float(default=0, precision=2, description="Width")
    height = Float(default=0, precision=2, description="Height")
    dimension_uom = ManyToOne(
        "UoM",
        related_name="package_type_dimensions",
        description="Dimension UoM",
        on_delete="SET NULL",
        hint="Unit of measure for dimensions (e.g., cm, in)",
    )

    # Weight
    base_weight = Float(
        default=0,
        precision=3,
        description="Empty Weight",
        hint="Weight of the empty package",
    )
    max_weight = Float(
        default=0,
        precision=3,
        description="Max Weight",
        hint="Maximum allowed total weight",
    )
    weight_uom = ManyToOne(
        "UoM",
        related_name="package_type_weights",
        description="Weight UoM",
        on_delete="SET NULL",
        hint="Unit of measure for weight (e.g., kg, lb)",
    )

    # Volume
    max_volume = Float(
        default=0,
        precision=4,
        description="Max Volume",
        hint="Maximum volume capacity",
    )
    volume_uom = ManyToOne(
        "UoM",
        related_name="package_type_volumes",
        description="Volume UoM",
        on_delete="SET NULL",
    )

    # Type classification
    package_carrier_type = Selection(
        choices=["None", "Small Box", "Medium Box", "Large Box", "Pallet", "Envelope"],
        default="None",
        max_length=20,
        description="Carrier Type",
        hint="Classification for shipping carrier integration",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="package_types",
        description="Company",
        on_delete="CASCADE",
    )

    async def compute_volume(self):
        """Calculate volume from dimensions."""
        if self.length and self.width and self.height:
            return self.length * self.width * self.height
        return 0


class Package(Model):
    """
    A physical package that can contain products.

    Packages can be used for:
    - Grouping items for shipping
    - Tracking pallets/containers across locations
    - Managing reusable packaging materials
    """

    _verbose_name = "Package"
    _order_by = ["name DESC"]

    name = Char(
        max_length=255,
        required=True,
        description="Package Reference",
        index=True,
    )
    package_type = ManyToOne(
        "PackageType",
        related_name="packages",
        description="Package Type",
        on_delete="SET NULL",
    )

    # Location tracking
    location = ManyToOne(
        "Location",
        related_name="packages",
        description="Location",
        on_delete="SET NULL",
        hint="Current location of the package",
    )

    # Contents
    stock_levels = OneToMany(
        related_model="StockLevel",
        related_name="package",
        description="Contents",
    )

    # Weight tracking
    shipping_weight = Float(
        default=0,
        precision=3,
        description="Shipping Weight",
        calculate="compute_shipping_weight",
        store=True,
    )

    # Parent package (for nested packages, e.g., boxes on a pallet)
    parent_package = ManyToOne(
        "Package",
        related_name="child_packages",
        description="Parent Package",
        on_delete="SET NULL",
        hint="Parent package if nested (e.g., pallet containing boxes)",
    )
    child_packages = OneToMany(
        related_model="Package",
        related_name="parent_package",
        description="Child Packages",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="packages",
        description="Company",
        on_delete="CASCADE",
    )

    @Model.validate("parent_package")
    async def validate_no_parent_cycle(self):
        """Prevent circular parent-child relationships (self or ancestor-of-self)."""
        await assert_no_parent_cycle(self, "parent_package")

    async def create(cls, records):
        """Generate package name from sequence if not provided."""
        from datetime import date

        Sequence = get_model("Sequence")

        for record in records:
            name_val = record.get("name") if isinstance(record, dict) else record.name
            if not name_val:
                record["name"] = await Sequence.get_next("package_sequence", date.today())

        return await super().create(records)

    @Model.calculate("stock_levels", "stock_levels__quantity", "package_type")
    async def compute_shipping_weight(self):
        """Calculate total shipping weight (contents + package weight).

        Uses prefetch_related to avoid N+1 queries when iterating stock levels.
        """
        await self.fetch_related("package_type")

        # Prefetch stock levels with their related product data in one query
        StockLevel = get_model("StockLevel")
        stock_levels = (
            await StockLevel.filter(package=self).prefetch_related("product_variant", "product_variant__product").all()
        )

        total_weight = 0

        # Add content weights - product data is already prefetched
        for stock_level in stock_levels:
            if stock_level.product_variant and stock_level.product_variant.product:
                product = stock_level.product_variant.product
                if product.weight:
                    total_weight += product.weight * (stock_level.quantity or 0)

        # Add package base weight
        if self.package_type and self.package_type.base_weight:
            total_weight += self.package_type.base_weight

        self.shipping_weight = total_weight

    async def get_contents_summary(self):
        """Get a summary of package contents."""
        await self.fetch_related("stock_levels")
        contents = []

        for stock_level in self.stock_levels or []:
            await stock_level.fetch_related("product_variant", "lot")
            contents.append(
                {
                    "product_variant": stock_level.product_variant,
                    "quantity": stock_level.quantity,
                    "lot": stock_level.lot,
                }
            )

        return contents

    async def action_unpack(self):
        """
        Unpack this package, moving all stock levels to the package's location
        without a package reference.
        """
        if not self.location:
            raise UserError("Package has no location set.")

        await self.fetch_related("stock_levels")

        for stock_level in self.stock_levels or []:
            await stock_level.update(package=None)

        # Also unlink child packages
        await self.fetch_related("child_packages")
        for child in self.child_packages or []:
            await child.update(parent_package=None)

    async def move_to_location(self, new_location, _visited=None):
        """
        Move this package and all its contents to a new location.

        Uses cycle detection to prevent infinite recursion if there's
        a circular reference in child packages.

        Args:
            new_location: Location to move to
            _visited: Internal set to track visited packages (cycle detection)
        """
        # Initialize cycle detection
        if _visited is None:
            _visited = set()

        if self.id in _visited:
            # Already processed this package - skip to prevent infinite loop
            return
        _visited.add(self.id)

        # Update package location
        self.location = new_location
        await self.save()

        # Update all stock level locations
        await self.fetch_related("stock_levels")
        for stock_level in self.stock_levels or []:
            await stock_level.update(location=new_location)

        # Move child packages too
        await self.fetch_related("child_packages")
        for child in self.child_packages or []:
            await child.move_to_location(new_location, _visited)


class PackageLevel(Model):
    """
    Package level represents the intention to use a package in a transfer.
    Links a package to a transfer for tracking purposes.
    """

    _verbose_name = "Package Level"

    package = ManyToOne(
        "Package",
        related_name="package_levels",
        required=True,
        description="Package",
        on_delete="CASCADE",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="package_levels",
        required=True,
        description="Transfer",
        on_delete="CASCADE",
    )

    # State
    is_done = Boolean(default=False, description="Done")

    # Company
    company = ManyToOne(
        "Company",
        related_name="package_levels",
        description="Company",
        on_delete="CASCADE",
    )

    async def action_mark_done(self):
        """Mark this package level as done."""
        self.is_done = True
        await self.save()
