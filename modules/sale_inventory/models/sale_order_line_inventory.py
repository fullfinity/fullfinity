import math

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class SaleOrderLineInventory(Model):
    """Extension of SaleOrderLine to add inventory/delivery tracking."""

    __inherit__ = "SaleOrderLine"

    # === Quantity Tracking ===
    # Note: move_lines OneToMany is automatically created by TransferLineSales.sale_line ManyToOne
    qty_delivered = Float(
        description="Delivered",
        default=0.0,
        calculate="compute_qty_delivered",
        store=True,
    )

    # === Per-line route override ===
    # When set, this route is used to fulfill this line specifically — useful
    # for drop-shipping a single product on an otherwise standard order, or
    # forcing a particular supply method.
    route = ManyToOne(
        "Route",
        related_name="sale_order_lines",
        description="Route",
        on_delete="SET NULL",
        hint="Override the default route for this line. Leave empty to use product/warehouse defaults.",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("move_lines", "move_lines__done_qty", "move_lines__transfer_state")
    async def compute_qty_delivered(self):
        """Compute delivered quantity from stock moves.

        For kit products, uses ratio-based computation:
        qty_delivered = floor(min(component_done / kit_component_qty)) across all components.

        For regular products, sums done_qty from completed transfer lines.
        """
        await self.fetch_related("product_variant")
        if self.product_variant:
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product
            if product and product.is_kit:
                self.qty_delivered = await self._compute_kit_qty_delivered(product)
                return

        # Standard computation for non-kit products
        await self.fetch_related("move_lines")

        total_delivered = 0.0
        for move in self.move_lines or []:
            if move.transfer_state == "Done":
                total_delivered += move.done_qty or 0.0

        self.qty_delivered = total_delivered

    async def _compute_kit_qty_delivered(self, product):
        """Compute delivered qty for a kit sale line using component ratios.

        Uses recursive BOM flattening to handle nested kits. For each leaf
        component, calculates how many complete kits worth have been delivered,
        then takes the minimum across all components.

        Example: Kit has BOM qty=1, components: 2x A + 3x B, sale qty = 5
          - 10x A delivered, 12x B delivered
          - Ratio A: 10/2 = 5.0, Ratio B: 12/3 = 4.0
          - qty_delivered = min(5.0, 4.0) = 4
        """
        env = env_ctx.get()
        Bom = get_model("Bom")

        bom = await Bom.find_bom(product=product.id, product_variant=self.product_variant, type="Kit")

        if not bom:
            return 0.0

        components = await bom.get_flattened_components()

        if not components:
            return 0.0

        await self.fetch_related("move_lines")

        # Build a map of component_variant_id -> total done_qty from move_lines
        component_done = {}
        for move in self.move_lines or []:
            if move.transfer_state == "Done":
                await move.fetch_related("product_variant")
                vid = move.product_variant.id if move.product_variant else None
                if vid:
                    component_done[vid] = component_done.get(vid, 0) + (move.done_qty or 0)

        # Calculate the minimum ratio across all flattened components
        min_ratio = float("inf")
        for variant_id, qty_per_unit in components.items():
            if qty_per_unit <= 0:
                continue
            done = component_done.get(variant_id, 0)
            ratio = done / qty_per_unit
            min_ratio = min(min_ratio, ratio)

        if min_ratio == float("inf"):
            return 0.0

        return max(0, math.floor(min_ratio))
