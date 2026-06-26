from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class WarehouseMrp(Model):
    """Extension of Warehouse to add manufacturing locations and steps."""

    __inherit__ = "Warehouse"

    manufacturing_steps = Selection(
        choices=["Direct", "Two-Step", "Three-Step"],
        default="Direct",
        max_length=20,
        description="Manufacturing Steps",
        hint="Direct: Pick components straight to production. Two-Step: Pick to staging, then to production. Three-Step: Pick, QC, then to production.",
    )

    location_production = ManyToOne(
        "Location",
        related_name="warehouses_as_production",
        description="Production Location",
        on_delete="SET NULL",
        hint="Virtual location for work-in-progress during manufacturing.",
    )
    location_pre_production = ManyToOne(
        "Location",
        related_name="warehouses_as_pre_production",
        description="Pre-Production Location",
        on_delete="SET NULL",
        hint="Staging area for components before production (Two-Step/Three-Step).",
    )
    location_pick_qc = ManyToOne(
        "Location",
        related_name="warehouses_as_pick_qc",
        description="Pick QC Location",
        on_delete="SET NULL",
        hint="Quality control for picked components (Three-Step).",
    )

    manufacturing_route = ManyToOne(
        "Route",
        related_name="manufacturing_warehouses",
        description="Manufacturing Route",
        on_delete="SET NULL",
        hint="Route for manufacturing replenishment.",
    )

    async def create(cls, records):
        """Extend to create production location for new warehouses."""
        result = await super().create(records)

        for warehouse in result:
            await warehouse._create_manufacturing_locations()

        return result

    async def update(cls, records, **vals):
        """Create new locations if manufacturing_steps changes."""
        steps_changed = []
        if "manufacturing_steps" in vals:
            for record in records:
                if vals["manufacturing_steps"] != record.manufacturing_steps:
                    steps_changed.append(record)

        result = await super().update(records, **vals)

        for record in steps_changed:
            await record._create_manufacturing_locations()

        return result

    async def _create_manufacturing_locations(self):
        """Create manufacturing locations based on steps configuration."""
        Location = get_model("Location")
        await self.fetch_related("location_root")

        if not self.location_root:
            return

        updates = {}

        # Always create Production location
        if not self.location_production:
            prod_loc = await Location.create(
                name="Production",
                warehouse=self,
                parent=self.location_root,
                location_type="Production",
            )
            updates["location_production"] = prod_loc

        # Pre-Production staging (Two-Step or Three-Step)
        if self.manufacturing_steps in ["Two-Step", "Three-Step"] and not self.location_pre_production:
            pre_prod_loc = await Location.create(
                name="Pre-Production",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )
            updates["location_pre_production"] = pre_prod_loc

        # Pick QC (Three-Step only)
        if self.manufacturing_steps == "Three-Step" and not self.location_pick_qc:
            qc_loc = await Location.create(
                name="Pick QC",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )
            updates["location_pick_qc"] = qc_loc

        if updates:
            await self.update(**updates)

    def get_manufacturing_pick_chain(self):
        """Get the location chain for manufacturing component picking.

        Returns list of (source, destination) location pairs.
        Direct: Stock → Production
        Two-Step: Stock → Pre-Production → Production
        Three-Step: Stock → Pick QC → Pre-Production → Production
        """
        if self.manufacturing_steps == "Three-Step":
            chain = [self.location_stock, self.location_pick_qc, self.location_pre_production, self.location_production]
        elif self.manufacturing_steps == "Two-Step":
            chain = [self.location_stock, self.location_pre_production, self.location_production]
        else:
            chain = [self.location_stock, self.location_production]

        if any(loc is None for loc in chain):
            raise UserError(
                f"Warehouse '{self.name}' is configured for {self.manufacturing_steps} manufacturing "
                f"but is missing required locations. Reconfigure the warehouse or create the missing locations."
            )
        return chain
