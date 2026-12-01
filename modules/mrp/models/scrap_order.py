# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import field_label


class ScrapOrderMrp(Model):
    """Extension of ScrapOrder to add manufacturing order link."""

    __inherit__ = "ScrapOrder"

    # Link to Manufacturing Order
    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="scrap_orders",
        description="Manufacturing Order",
        on_delete="SET NULL",
        hint="The manufacturing order this scrap originated from.",
    )

    # Which OPERATION produced the waste. Scrap booked against the order as a whole
    # says a run went wrong; booked against the operation it says which machine did it,
    # and that is the only way the quality term of that machine's OEE can be measured.
    # Optional: scrap found later, off the floor, belongs to no operation.
    work_order = ManyToOne(
        "WorkOrder",
        related_name="scrap_orders",
        description="Operation",
        on_delete="SET NULL",
        hint="The operation this scrap came off, when it is known.",
        filter="Q(manufacturing_order=manufacturing_order)",
    )

    # The order supplies the scrap's source location too (`compute_source_location`,
    # extending inventory's), on every path — the form, the shop floor, the API.
    @Model.calculate("manufacturing_order", "transfer", "product_variant")
    async def compute_source_location(self):
        """Where the order's materials sit: its components while it runs
        (`ManufacturingOrder.component_location`), its output once it is Done
        (`ManufacturingOrder.output_location` — the components are consumed by then). The
        product is left to the user. With no order, inventory's answer (a transfer's goods,
        else what is set, else the main stock location)."""
        await super().compute_source_location()
        await self.fetch_related(
            "manufacturing_order",
            "manufacturing_order__source_location",
            "manufacturing_order__picking_transfer",
            "manufacturing_order__component_transfer",
            "manufacturing_order__picking_transfer__source_location",
            "manufacturing_order__component_transfer__source_location",
        )
        for scrap in self:
            order = scrap.manufacturing_order
            if not order:
                continue
            if order.state == "Done":
                location = await order.output_location()
            else:
                location = order.loaded_component_location()
            if location:
                scrap.source_location = location

    async def holding_transfer_ids(self):
        """A scrap raised against a manufacturing order may also take a component the order
        holds reserved — the hold sits on the transfers of its component chain."""
        ids = await super().holding_transfer_ids()
        if self.manufacturing_order_id:
            await self.fetch_related("manufacturing_order", "manufacturing_order__picking_transfer")
            order = self.manufacturing_order
            if order.picking_transfer:
                ids += [
                    leg.id for leg in await order.chain_transfers(order.picking_transfer)
                    if leg.id not in ids
                ]
        return ids

    @Model.validate("manufacturing_order", "product_variant", "lot")
    async def validate_belongs_to_order(self):
        """A scrap raised against a manufacturing order is of something that order deals in
        (its product, a component, a by-product), and a lot of its finished product is one it
        produced. The product picker offers only those; this holds on every other path."""
        if not self.manufacturing_order_id or self.state == "Done":
            return
        await self.fetch_related("manufacturing_order")
        order = self.manufacturing_order
        if self.product_variant_id and self.product_variant_id not in await order.material_variant_ids():
            if order.state == "Done":
                raise UserError(
                    t(
                        "{order} is done, so its components are used up. Choose its finished "
                        "product or one of its by-products.",
                        order=order.name,
                    )
                )
            raise UserError(
                t(
                    "{order} neither makes nor uses this product. Choose its finished product "
                    "or one of its components.",
                    order=order.name,
                )
            )
        # A lot of the FINISHED product must be one the order produced. A component's lot is
        # left to the product's own lots: a damaged unit can come off the shelf before the
        # order ever reserved it, so "the order's lots" would refuse a genuine scrap.
        if (
            self.lot_id
            and self.product_variant_id == order.product_variant_id
            and self.lot_id not in await order.produced_lot_ids()
        ):
            raise UserError(
                t(
                    "{order} did not produce this {field}. Choose one of the lots or serial "
                    "numbers it produced.",
                    field=field_label(get_model("ScrapOrder"), "lot"),
                    order=order.name,
                )
            )
