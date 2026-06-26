from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime


class UnbuildOrder(Model):
    """
    Unbuild Order - reverse manufacturing (disassembly).

    Takes a finished product and breaks it down into its BOM components.
    The reverse of a Manufacturing Order:
    - Finished product is consumed from stock
    - Components are produced into stock
    """

    _verbose_name = "Unbuild Order"
    _collaborate = True
    _track = True
    _order_by = ["id DESC"]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    state = Selection(
        choices=["Draft", "Done"],
        default="Draft",
        description="Status",
    )

    product = ManyToOne(
        "Product",
        related_name="unbuild_orders",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="unbuild_orders",
        required=True,
        description="Product Variant",
        on_delete="RESTRICT",
    )
    bom = ManyToOne(
        "Bom",
        related_name="unbuild_orders",
        required=True,
        description="Bill of Materials",
        on_delete="RESTRICT",
    )
    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity to Unbuild",
        precision="uom__rounding",
    )
    uom = ManyToOne(
        "UoM",
        related_name="unbuild_orders",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )

    # Lot of the finished product being disassembled
    lot = ManyToOne(
        "Lot",
        related_name="unbuild_orders",
        description="Lot/Serial Number",
        on_delete="SET NULL",
    )

    # Optional link to the original MO
    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="unbuild_orders",
        description="Original Manufacturing Order",
        on_delete="SET NULL",
    )

    # Locations
    source_location = ManyToOne(
        "Location",
        related_name="unbuild_orders_source",
        required=True,
        description="Source Location",
        on_delete="RESTRICT",
        hint="Where the finished product is taken from.",
        default=lambda self: self.get_default_location(),
    )
    dest_location = ManyToOne(
        "Location",
        related_name="unbuild_orders_dest",
        required=True,
        description="Destination Location",
        on_delete="RESTRICT",
        hint="Where the recovered components go.",
        default=lambda self: self.get_default_location(),
    )

    unbuild_date = Datetime(description="Unbuild Date")
    company = ManyToOne(
        "Company",
        related_name="unbuild_orders",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    note = Text(description="Notes")

    async def get_default_location(self):
        env = env_ctx.get()
        company = await get_user_company(self)
        if company:
            Warehouse = get_model("Warehouse")
            warehouse = await Warehouse.filter(company=company).order_by("sequence ASC").first()
            if warehouse:
                await warehouse.fetch_related("location_stock")
                return warehouse.location_stock
        return None

    @Model.calculate()
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"UB/{str(record.id).zfill(5)}"

    async def create(cls, records):
        result = await super().create(records)
        for ub in result:
            await ub.compute_name()
            await ub.update(name=ub.name)
        return result

    @Model.ui_effect("product")
    async def on_product_change(self):
        if self.product:
            await self.fetch_related("product")
            env = env_ctx.get()

            ProductVariant = get_model("ProductVariant")
            variant = await ProductVariant.filter(product=self.product, active=True).first()
            if variant:
                self.product_variant = variant

            Bom = get_model("Bom")
            bom = await Bom.find_bom(product=self.product, product_variant=self.product_variant, type="Normal")
            if bom:
                self.bom = bom

            await self.product.fetch_related("uom")
            if self.product.uom:
                self.uom = self.product.uom

    @Model.ui_effect("product_variant")
    async def on_product_variant_change(self):
        """Re-resolve BOM when variant changes."""
        if self.product_variant and self.product:
            Bom = get_model("Bom")
            bom = await Bom.find_bom(product=self.product, product_variant=self.product_variant, type="Normal")
            if bom:
                self.bom = bom

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity or 0) <= 0:
            raise UserError("Quantity must be greater than zero.")

    @Model.validate("bom")
    async def validate_bom_type(self):
        if self.bom:
            await self.fetch_related("bom")
            if self.bom.type != "Normal":
                raise UserError("Unbuild orders can only use Normal BOMs.")

    async def action_unbuild(self):
        """
        Execute the unbuild:
        1. Consume the finished product (Source -> Production)
        2. Produce components into stock (Production -> Dest)
        """
        if self.state != "Draft":
            raise UserError("Only draft unbuild orders can be processed.")

        env = env_ctx.get()
        TransferMove = get_model("TransferMove")
        Location = get_model("Location")

        await self.fetch_related(
            "product_variant",
            "bom",
            "lot",
            "source_location",
            "dest_location",
        )

        # Get production location
        prod_loc = await Location.filter(location_type="Production").first()
        if not prod_loc:
            raise UserError("No Production location found.")

        # 1. Consume the finished product: Source -> Production
        await TransferMove.record(
            product_variant=self.product_variant,
            quantity=self.quantity,
            source_location=self.source_location,
            dest_location=prod_loc,
            move_type="Internal",
            lot=self.lot,
            origin=self.name,
        )

        # 2. Produce components: Production -> Destination
        await self.bom.fetch_related("lines")
        bom_qty = self.bom.quantity or 1.0
        ratio = (self.quantity or 1) / bom_qty

        for bom_line in self.bom.lines or []:
            await bom_line.fetch_related("component_variant")
            component_qty = (bom_line.quantity or 0) * ratio

            if component_qty <= 0:
                continue

            await TransferMove.record(
                product_variant=bom_line.component_variant,
                quantity=component_qty,
                source_location=prod_loc,
                dest_location=self.dest_location,
                move_type="Internal",
                origin=self.name,
            )

        await self.update(
            state="Done",
            unbuild_date=datetime.now(),
        )
