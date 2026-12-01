# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import name_search_ctx


class ProductMrp(Model):
    """Extension of Product with manufacturing fields."""

    __inherit__ = "Product"

    # mrp can fulfil procure-on-demand via a Manufacture route, so it contributes
    # the "On Demand" procurement mode (base inventory ships only "To Stock").
    _selection_add = {"procurement_trigger": ["On Demand", "To Order"]}
    # A product left On Demand once nothing can procure on demand is a product with no way
    # to be supplied at all, so these fall back to the base mode rather than blank: "To Stock"
    # is what an inventory-only install can actually honour, and it is the field's own default.
    _selection_ondelete = {"procurement_trigger": {"On Demand": "To Stock", "To Order": "To Stock"}}

    manufacturing_lead_time = Integer(
        default=0,
        description="Manufacturing Lead Time (days)",
        hint="Average number of days to manufacture this product.",
    )

    mo_count = Integer(
        default=0,
        description="Manufacturing Orders",
        calculate="compute_mo_count",
        store=False,
    )

    @Model.calculate()
    async def compute_mo_count(self):
        """One grouped count for the whole page, not a query per product.

        Not an `aggregate=Count(...)`: an MO is raised for a VARIANT, so the count walks
        variant -> product, and an aggregate counts only a direct collection.
        """
        records = [record for record in self]
        for record in records:
            record.mo_count = 0
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        rows = (
            await get_model("ManufacturingOrder")
            .filter(Q(product_variant__product__in=ids))
            .order_by()
            .annotate(mo_count=Count())
            .group_by("product_variant__product__id")
            .all()
        )
        by_product = {
            row["product_variant__product__id"]: row.get("mo_count") or 0 for row in rows
        }
        for record in records:
            record.mo_count = by_product.get(record.id, 0)

    async def action_view_boms(self):
        """View all BOMs for this product (Kit + Normal)."""
        return await get_action(
            identifier="mrp_bom_action",
            global_filter=f"Q(product__id__eq={self.id})",
        )

    async def action_view_manufacturing_orders(self):
        """View manufacturing orders for this product."""
        return await get_action(
            identifier="manufacturing_order_action",
            global_filter=f"Q(product_variant__product__id__eq={self.id})",
        )


class ProductVariantMrp(Model):
    """Mirror the "On Demand" procurement mode onto the variant's related field, and count
    manufacturing per variant — an MO is raised for a VARIANT, so the template's total answers
    a different question than the one asked on this form."""

    __inherit__ = "ProductVariant"

    async def name_search(cls, term=None, limit=5, filters=None, operator="icontains"):
        # A product picker that names a manufacturing order (`ctx: {order_materials:
        # "[manufacturing_order]"}`, a scrap raised against it) offers only what that order
        # makes, consumes or gives off. Every other variant picker sends no such ctx.
        order_id = name_search_ctx.get().get("order_materials")
        if isinstance(order_id, dict):
            order_id = order_id.get("id")
        if order_id:
            order = await get_model("ManufacturingOrder").filter(id=order_id).first()
            scope = Q(id__in=sorted(await order.material_variant_ids() if order else set()))
            filters = (filters & scope) if filters is not None else scope
        return await super().name_search(term=term, limit=limit, filters=filters, operator=operator)

    _selection_add = {"procurement_trigger": ["On Demand", "To Order"]}
    # A product left On Demand once nothing can procure on demand is a product with no way
    # to be supplied at all, so these fall back to the base mode rather than blank: "To Stock"
    # is what an inventory-only install can actually honour, and it is the field's own default.
    _selection_ondelete = {"procurement_trigger": {"On Demand": "To Stock", "To Order": "To Stock"}}

    # A per-variant OVERRIDE, not a proxy of the product's value: variants of one product
    # genuinely differ in how long they take to make (a 50m cable is not a 5m cable), and an
    # MO is raised for a VARIANT, so this is the level the schedule actually asks about.
    #
    # Blank = inherit the product's — the same shape `cost` uses against `cost_price`. It is
    # deliberately NOT a `related_field`: that would write through to the template, so editing
    # the lead time on one variant would silently change every other variant of the product.
    manufacturing_lead_time = Integer(
        nullable=True,
        description="Manufacturing Lead Time (days)",
        hint="Days to manufacture THIS variant. Leave blank to use the product's lead time.",
    )
    effective_manufacturing_lead_time = Integer(
        default=0,
        description="Manufacturing Lead Time (days)",
        calculate="compute_effective_manufacturing_lead_time",
        store=False,
        hint="The lead time actually scheduled against: this variant's, or the product's when blank.",
    )

    @Model.calculate("manufacturing_lead_time", "product__manufacturing_lead_time")
    async def compute_effective_manufacturing_lead_time(self):
        for record in self:
            if record.manufacturing_lead_time is not None:
                record.effective_manufacturing_lead_time = record.manufacturing_lead_time
                continue
            record.effective_manufacturing_lead_time = (
                record.product.manufacturing_lead_time or 0
            ) if record.product else 0

    mo_count = Integer(
        default=0,
        description="Manufacturing Orders",
        aggregate=Count("manufacturing_orders"),
        store=False,
    )

    async def action_view_boms(self):
        """This variant's BoMs (its own + the product-wide ones), in the manufacturing list."""
        return await get_action(
            identifier="mrp_bom_action",
            global_filter=(
                f"Q(product__id__eq={self.product_id}) & "
                f"(Q(product_variant__id__eq={self.id}) | Q(product_variant=None))"
            ),
        )

    async def action_view_manufacturing_orders(self):
        """Manufacturing orders raised for THIS variant."""
        return await get_action(
            identifier="manufacturing_order_action",
            global_filter=f"Q(product_variant__id__eq={self.id})",
        )
