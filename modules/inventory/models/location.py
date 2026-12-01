# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Location(Model):
    _verbose_name = "Location"
    _name_field = "complete_name"
    _order_by = ["complete_name ASC"]
    # Opts into the hierarchy primitive: an indexed, stored `parent_path` of IDS plus the
    # cycle guard. `complete_name` stays — it is the human-readable path a user picks from
    # and sorts by — but it is a poor SUBTREE KEY: built from names, it is only as stable
    # and unambiguous as the names in it. A location legitimately called "A/B" forges a
    # level that isn't there, and two companies both running "WH/Stock" collide by
    # construction (which is why the reservation search needs an explicit company
    # predicate). Ids can do neither, so subtree membership keys on parent_path.
    _parent_field = "parent"

    # The shipped locations ("Customers", "Input", "Disposal") are vocabulary; a warehouse
    # shelf the customer names is not, and is never touched — only rows carrying an authored
    # identifier are filled in. See Journal for the full reasoning.
    name = Char(max_length=255, description="Location Name", required=True, translate=True)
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
        # Only a Storage or Group location nests others; a virtual endpoint is a leaf.
        filter="Q(location_type__in=['Storage', 'Group'])",
    )
    location_type = Selection(
        choices=["Storage", "Supplier", "Customer", "Adjustment", "Production", "Transit", "Disposal", "Group"],
        default="Storage",
        max_length=20,
        description="Location Type",
        hint=(
            "Storage: Physical warehouse location.\n"
            "Supplier/Customer: External locations.\n"
            "Adjustment: Inventory corrections.\n"
            "Production: Manufacturing.\n"
            "Transit: Inter-warehouse transfers.\n"
            "Disposal: Scrapped items.\n"
            "Group: Container for other locations."
        ),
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
        choices=["FIFO", "LIFO", "FEFO", "Closest"],
        default="FIFO",
        max_length=20,
        description="Removal Strategy",
        hint=(
            "FIFO: First In First Out.\n"
            "LIFO: Last In First Out.\n"
            "FEFO: First Expiry First Out.\n"
            "Closest: take from whichever bin comes earliest on the pick path, so pickers walk less — use it for goods with no shelf life to manage."
        ),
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
    pick_sequence = Integer(
        default=0,
        index=True,
        description="Pick Path Order",
        hint="Where this bin falls in the order pickers actually walk. Leave at 0 to derive "
        "the order from the coordinates above; set it when the real route through the "
        "warehouse doesn't follow the aisle numbering.",
    )
    capacity_qty = Float(
        default=0.0,
        precision=3,
        description="Capacity",
        hint="The most this location can hold, counted in each product's own unit. Putaway rules "
        "that check capacity skip it once it is full. Leave at 0 for no limit.",
    )

    @Model.validate("barcode")
    async def validate_barcode_unique(self):
        """Ensure barcode is unique when provided (non-empty)."""
        if self.barcode:
            Location = get_model("Location")
            existing = await Location.filter(barcode=self.barcode).first()
            if existing and existing.id != self.id:
                raise UserError(
                    t(
                        "Barcode '{barcode}' is already used by location '{location}'.",
                        barcode=self.barcode,
                        location=existing.complete_name,
                    )
                )

    def traversal_key(self):
        """Sort key placing this bin in the order a picker walks past it.

        An explicit `pick_sequence` wins and those bins come first, because someone has
        stated the real route; everything else falls back to aisle/shelf/height. One
        definition, used by both the batch pick-path optimiser and the Closest removal
        strategy, so reservation and walking order can't disagree.
        """
        if self.pick_sequence:
            return (0, self.pick_sequence, 0, 0)
        return (1, self.posx, self.posy, self.posz)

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
            if record.parent:
                parent_name = record.parent.complete_name or record.parent.name or ""
                record.complete_name = f"{parent_name}/{record.name}" if parent_name else record.name
            else:
                record.complete_name = record.name or ""

    async def scrap_location_for(cls, company=None):
        """Where goods written off by ``company`` go: its own scrap location → a shared
        (company-less) one → any scrap location → any scrap-named location.

        The one answer to "which scrap location", for a scrap order and for anything else
        that writes stock off. An unfiltered ``first()`` returns another company's scrap
        location, which then can't be the destination of a scrap that belongs to a different
        company. Fresh queries each (not a reused queryset) so a no-match company filter
        can't strand the fallback."""
        if company:
            loc = await cls.filter(is_scrap=True, warehouse__company=company).order_by("id ASC").first()
            if loc:
                return loc
            loc = await cls.filter(is_scrap=True, warehouse=None).order_by("id ASC").first()
            if loc:
                return loc
        loc = await cls.filter(is_scrap=True).order_by("id ASC").first()
        if loc:
            return loc
        return await cls.filter(name__icontains="scrap").order_by("id ASC").first()

    def is_storage_location(self):
        """Check if this is a physical storage location."""
        return self.location_type == "Storage"

    def is_logical_location(self):
        """Check if this is a logical location (supplier, customer, adjustment, etc.)."""
        return self.location_type in ["Supplier", "Customer", "Adjustment", "Production", "Transit", "Disposal"]
