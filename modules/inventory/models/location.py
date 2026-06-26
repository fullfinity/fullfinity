from fullfinity.engine.base import *


class Location(Model):
    _verbose_name = "Location"
    _name_field = "complete_name"
    _order_by = ["complete_name ASC"]

    name = Char(max_length=255, description="Location Name", required=True)
    # Soft-delete: decommission a location without deleting it (which would orphan
    # historical stock moves / valuation layers). An `active` Boolean auto-enables
    # archivability — reads exclude archived locations unless include_archived().
    active = Boolean(default=True, description="Active")
    complete_name = Char(
        max_length=500,
        description="Full Path",
        calculate="compute_complete_name",
        store=True,
        index=True,
    )
    parent = ManyToOne(
        "Location",
        related_name="child_locations",
        description="Parent Location",
        on_delete="SET NULL",
    )
    location_type = Selection(
        choices=["Storage", "Supplier", "Customer", "Adjustment", "Production", "Transit", "Disposal", "Group"],
        default="Storage",
        max_length=20,
        description="Location Type",
        hint="Storage: Physical warehouse location. Supplier/Customer: External locations. Adjustment: Inventory corrections. Production: Manufacturing. Transit: Inter-warehouse transfers. Disposal: Scrapped items. Group: Container for other locations.",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="locations",
        description="Warehouse",
        on_delete="CASCADE",
    )
    # Company scoping - derived from warehouse
    company = ManyToOne(
        "Company",
        related_name="locations",
        description="Company",
        related_field="warehouse__company",
        on_delete="CASCADE",
    )
    removal_strategy = Selection(
        choices=["FIFO", "LIFO", "FEFO"],
        default="FIFO",
        max_length=20,
        description="Removal Strategy",
        hint="FIFO: First In First Out, LIFO: Last In First Out, FEFO: First Expiry First Out",
    )
    is_scrap = Boolean(
        default=False,
        description="Is a Scrap Location",
        hint="Check this box to allow using this location for scrapped products.",
    )
    barcode = Char(max_length=100, description="Barcode", index=True)
    posx = Integer(default=0, description="Corridor (X)")
    posy = Integer(default=0, description="Shelves (Y)")
    posz = Integer(default=0, description="Height (Z)")
    capacity_qty = Float(
        default=0.0,
        precision=3,
        description="Capacity Quantity",
        hint="Maximum quantity this location can hold. 0 means unlimited.",
    )

    @Model.validate("barcode")
    async def validate_barcode_unique(self):
        """Ensure barcode is unique when provided (non-empty)."""
        if self.barcode:
            Location = get_model("Location")
            existing = await Location.filter(barcode=self.barcode).first()
            if existing and existing.id != self.id:
                raise UserError(f"Barcode '{self.barcode}' is already used by location '{existing.complete_name}'.")

    @Model.validate("posx", "posy", "posz")
    async def validate_coordinates(self):
        """Ensure location coordinates are non-negative."""
        if self.posx is not None and self.posx < 0:
            raise UserError("Corridor (X) coordinate cannot be negative.")
        if self.posy is not None and self.posy < 0:
            raise UserError("Shelves (Y) coordinate cannot be negative.")
        if self.posz is not None and self.posz < 0:
            raise UserError("Height (Z) coordinate cannot be negative.")

    @Model.validate("parent")
    async def validate_no_parent_cycle(self):
        """Prevent circular parent-child relationships (self or ancestor-of-self)."""
        await assert_no_parent_cycle(self, "parent")

    @Model.calculate("name", "parent", "parent__complete_name")
    async def compute_complete_name(self):
        for record in self:
            await record.fetch_related("parent")
            if record.parent:
                parent_name = record.parent.complete_name or record.parent.name or ""
                record.complete_name = f"{parent_name}/{record.name}" if parent_name else record.name
            else:
                record.complete_name = record.name or ""

    def is_storage_location(self):
        """Check if this is a physical storage location."""
        return self.location_type == "Storage"

    def is_logical_location(self):
        """Check if this is a logical location (supplier, customer, adjustment, etc.)."""
        return self.location_type in ["Supplier", "Customer", "Adjustment", "Production", "Transit", "Disposal"]
