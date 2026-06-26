from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProduceWizard(Model):
    """
    Wizard shown when clicking "Produce" on a Manufacturing Order.

    Components are managed on the MO form via transfer lines (lot/serial
    selection, quantity adjustments). This wizard collects:
    - Quantity to produce
    - Lot/serial assignment for the finished product

    On produce:
    1. Validates the picking transfer (consumes components)
    2. Creates finished goods (Production → Stock)
    """

    _transient = True
    _verbose_name = "Produce"

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="produce_wizards",
        required=True,
        description="Manufacturing Order",
        on_delete="CASCADE",
    )

    # Display info
    product_name = Char(
        max_length=255,
        description="Product",
        readonly=True,
    )
    uom = ManyToOne(
        "UoM",
        related_name="produce_wizards",
        description="Unit of Measure",
        on_delete="SET NULL",
        readonly=True,
    )
    remaining_qty = Float(
        description="Remaining Quantity",
        readonly=True,
        suffix_field="uom",
    )

    # Production details
    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity to Produce",
        suffix_field="uom",
    )
    product_tracking = Selection(
        choices=["None", "Lot", "Serial"],
        description="Tracking",
        readonly=True,
    )

    # Lot-tracked finished product
    lot_name = Char(
        max_length=100,
        description="Lot Number",
    )

    # Serial-tracked finished product
    serial_prefix = Char(
        max_length=100,
        description="Serial Number Prefix",
        hint="Serial numbers will be generated as {prefix}/0001, {prefix}/0002, etc.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        mo_id = context.get("active_id") or context.get("default_manufacturing_order")
        if not mo_id:
            return defaults

        MO = get_model("ManufacturingOrder")
        mo = await MO.filter(id=mo_id).prefetch_related("product_variant", "lot").first()
        if not mo:
            return defaults

        await mo.product_variant.fetch_related("product")
        product = mo.product_variant.product

        remaining = (mo.quantity or 0) - (mo.qty_produced or 0)

        defaults["manufacturing_order"] = mo_id
        defaults["product_name"] = product.name or ""
        await product.fetch_related("uom")
        if product.uom:
            defaults["uom"] = product.uom
        defaults["remaining_qty"] = remaining
        defaults["quantity"] = remaining
        defaults["product_tracking"] = product.tracking or "None"

        Sequence = get_model("Sequence")
        if product.tracking == "Lot":
            if mo.lot:
                defaults["lot_name"] = mo.lot.name
            else:
                defaults["lot_name"] = await Sequence.get_next("lot_number_sequence")
        elif product.tracking == "Serial":
            defaults["serial_prefix"] = await Sequence.get_next("serial_number_sequence")

        return defaults

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_produce(self):
        """Execute the production."""
        if not self.manufacturing_order:
            raise UserError("No manufacturing order specified.")

        await self.fetch_related("manufacturing_order")
        mo = self.manufacturing_order

        await mo.fetch_related(
            "product_variant",
            "picking_transfer",
            "source_location",
            "production_location",
            "dest_location",
        )
        await mo.product_variant.fetch_related("product")
        product = mo.product_variant.product

        qty = self.quantity or 0
        if qty <= 0:
            raise UserError("Quantity must be greater than zero.")

        remaining = (mo.quantity or 0) - (mo.qty_produced or 0)
        if qty > remaining:
            raise UserError(f"Cannot produce {qty}. Only {remaining} remaining.")

        # Material-availability gating (opt-in via Manufacturing settings).
        await mo.check_material_availability(produce_qty=qty)

        env = env_ctx.get()
        TransferMove = get_model("TransferMove")
        Lot = get_model("Lot")

        # 1. Consume components by validating the picking transfer
        if mo.picking_transfer:
            picking = mo.picking_transfer
            if picking.state not in ["Done", "Cancelled"]:
                # Set done_qty on transfer lines that don't have it yet
                TransferLine = get_model("TransferLine")
                pick_lines = await TransferLine.filter(transfer=picking).all()

                for pl in pick_lines:
                    if (pl.done_qty or 0) == 0:
                        await pl.update(done_qty=pl.planned_qty)

                if picking.state in ["Waiting"]:
                    await picking.action_reserve_stock()

                if picking.state in ["Ready", "In Progress", "Waiting"]:
                    await picking.with_ctx(skip_validate_wizard=True).action_validate()

        # 2. Produce finished goods
        if product.tracking == "Serial":
            int_qty = int(qty)
            if int_qty != qty:
                raise UserError("Serial-tracked products must be produced in whole quantities.")

            prefix = self.serial_prefix or mo.name
            for i in range(int_qty):
                sn = f"{prefix}/{str(i + 1).zfill(4)}"
                serial = await Lot.create(
                    name=sn,
                    product=product,
                    lot_type="Serial",
                )
                await TransferMove.record(
                    product_variant=mo.product_variant,
                    quantity=1,
                    source_location=mo.production_location,
                    dest_location=mo.dest_location,
                    move_type="Internal",
                    lot=serial,
                    origin=mo.name,
                )

        elif product.tracking == "Lot":
            lot_name = self.lot_name or mo.name
            lot = await Lot.filter(name=lot_name, product=product).first()
            if not lot:
                lot = await Lot.create(
                    name=lot_name,
                    product=product,
                    lot_type="Lot",
                )
            await mo.update(lot=lot)
            await TransferMove.record(
                product_variant=mo.product_variant,
                quantity=qty,
                source_location=mo.production_location,
                dest_location=mo.dest_location,
                move_type="Internal",
                lot=lot,
                origin=mo.name,
            )
        else:
            await TransferMove.record(
                product_variant=mo.product_variant,
                quantity=qty,
                source_location=mo.production_location,
                dest_location=mo.dest_location,
                move_type="Internal",
                origin=mo.name,
            )

        # 3. Produce by-products
        await mo.fetch_related("bom")
        await mo.bom.fetch_related("lines")
        bom_qty = mo.bom.quantity or 1.0
        bp_ratio = qty / bom_qty
        for bom_line in mo.bom.lines or []:
            if not bom_line.is_byproduct:
                continue
            await bom_line.fetch_related("component_variant")
            bp_qty = (bom_line.quantity or 0) * bp_ratio
            if bp_qty <= 0:
                continue
            await TransferMove.record(
                product_variant=bom_line.component_variant,
                quantity=bp_qty,
                source_location=mo.production_location,
                dest_location=mo.dest_location,
                move_type="Internal",
                origin=mo.name,
            )

        # 4. Handle partial production (backorder) or completion
        new_qty_produced = (mo.qty_produced or 0) + qty
        is_complete = new_qty_produced >= (mo.quantity or 0)

        if not is_complete:
            await mo._create_backorder(new_qty_produced)

        # 5. Complete work orders
        await mo.fetch_related("work_orders")
        for wo in mo.work_orders or []:
            if wo.state not in ["Done", "Cancelled"]:
                await wo.action_done()

        from datetime import datetime

        await mo.update(
            qty_produced=new_qty_produced,
            state="Done",
            actual_end=datetime.now(),
        )

        return {"type": "close", "reload": True}
