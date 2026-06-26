from fullfinity.engine.base import *


class BomLineMrp(Model):
    """Extension of BomLine to link components to operations and mark byproducts."""

    __inherit__ = "BomLine"

    operation = ManyToOne(
        "BomOperation",
        related_name="bom_lines",
        description="Consumed in Operation",
        on_delete="SET NULL",
        hint="If set, this component is consumed at this operation step.",
    )

    is_byproduct = Boolean(
        default=False,
        description="By-Product",
        hint="Mark as a secondary output produced alongside the main product.",
    )

    # =========================================================================
    # VALIDATION OVERRIDES
    # =========================================================================
    # Byproducts are outputs, not consumption inputs — the base validators
    # treat all lines as consumption, so we short-circuit them here when the
    # line is a byproduct. When it's a regular component, defer to super().

    @Model.validate("component_variant", "bom")
    async def validate_no_self_reference(self):
        if self.is_byproduct:
            return
        await super().validate_no_self_reference()

    @Model.validate("component_variant", "bom")
    async def validate_no_circular_reference(self):
        if self.is_byproduct:
            return
        await super().validate_no_circular_reference()

    async def _iter_cycle_check_lines(self, bom):
        """Exclude byproducts when walking nested BOMs for cycle detection —
        byproducts are outputs, so following them would produce false cycles."""
        BomLine = self.__class__
        return (
            await BomLine.filter(
                bom=bom,
                is_byproduct=False,
            )
            .prefetch_related("component_variant", "component_variant__product")
            .all()
        )
