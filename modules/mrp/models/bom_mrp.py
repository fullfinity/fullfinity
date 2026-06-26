from fullfinity.engine.base import *


class BomMrp(Model):
    """Extension of Bom to add Normal manufacturing type."""

    __inherit__ = "Bom"

    type = Selection(
        choices=["Kit", "Normal", "Subcontract"],
        default="Kit",
        description="BoM Type",
        hint="Kit: Components are delivered instead of the product itself. "
        "Normal: Components are consumed to manufacture the product in-house. "
        "Subcontract: A vendor manufactures the product from components you supply.",
    )

    picking_type = Selection(
        choices=["Direct", "Kit Picking"],
        default="Direct",
        description="Component Picking",
        hint="Direct: Components consumed from stock. Kit Picking: Components kitted before production.",
    )

    subcontractor = ManyToOne(
        "Contact",
        related_name="subcontract_boms",
        on_delete="SET NULL",
        description="Subcontractor",
        hint="Vendor that manufactures this product (required for Subcontract BoMs).",
    )

    @Model.validate("type", "subcontractor")
    def validate_subcontractor(self):
        if self.type == "Subcontract" and not self.subcontractor_id:
            raise ValidationError("A Subcontract BoM requires a subcontractor.")

    async def create(cls, records):
        """After creating a BOM, handle Kit vs Normal logic."""
        result = await super().create(records)

        for bom in result:
            if bom.type == "Normal":
                await bom.fetch_related("product")
                if bom.product and not bom.product.track_inventory:
                    await bom.product.update(track_inventory=True)

        return result
