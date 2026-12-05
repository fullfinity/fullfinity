# SPDX-License-Identifier: Apache-2.0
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

    cost_share = Float(
        default=0.0,
        precision=2,
        description="Cost Share (%)",
        hint="Share of the build cost this by-product carries. The main product carries "
             "whatever is left, so leaving every by-product at zero means the main "
             "product absorbs the whole cost of the run.",
        # A by-product is worth something — hides, offcuts, a second grade — and while
        # this was absent every run charged 100% of its cost to the main product. That
        # overstates its margin and prices the by-product at nothing, so it looks free
        # to give away.
    )

    def is_byproduct_output(self):
        return bool(self.is_byproduct)

    @Model.validate("cost_share")
    async def validate_cost_share(self):
        if not self.is_byproduct:
            return
        share = self.cost_share
        if share < 0 or share > 100:
            raise ValidationError(t("A cost share is a percentage between 0 and 100."))

        BomLine = self.__class__
        siblings = await BomLine.filter(bom=self.bom_id, is_byproduct=True).all()
        total = share + sum(
            line.cost_share for line in siblings if line.id != self.id
        )
        if total > 100:
            raise ValidationError(
                t("The by-products of this bill would carry {total}% of its cost, which "
                  "leaves nothing for the product itself.", total=round(total, 2))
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
