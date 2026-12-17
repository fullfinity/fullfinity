# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import field_label, field_labels
from datetime import datetime

from fullfinity.engine.utils import round_float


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

    # Once processed (Done) the disassembly stock moves have posted, so freeze backend edits.
    # Only `state` stays writable for workflow transitions; unbuild_date is written during the
    # Draft → Done transition (still Draft in the DB, so not yet frozen), never afterward.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Done'])",
    }]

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

    # What is taken apart, by which bill, in which unit and lot — resolved from the
    # original manufacturing order when one is named, else from the product, on every path
    # (the form, the API, an import): `compute_from_order`, `compute_from_product`,
    # `compute_bom`. Each stays editable until what it is resolved from changes.
    product = ManyToOne(
        "Product",
        related_name="unbuild_orders",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        calculate="compute_from_order",
        store=True,
        readonly=False,
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="unbuild_orders",
        required=True,
        description="Product Variant",
        on_delete="RESTRICT",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    bom = ManyToOne(
        "Bom",
        related_name="unbuild_orders",
        required=True,
        description="Bill of Materials",
        on_delete="RESTRICT",
        calculate="compute_bom",
        store=True,
        readonly=False,
    )
    # What the named order has left to take apart (`compute_quantity`), else one unit;
    # editable, so a partial unbuild just types less.
    quantity = Float(
        required=True,
        description="Quantity to Unbuild",
        precision="uom__rounding",
        suffix_field="uom",
        calculate="compute_quantity",
        store=True,
        readonly=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="unbuild_orders",
        description="Unit of Measure",
        on_delete="RESTRICT",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="unbuild_orders_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )

    # Lot of the finished product being disassembled
    lot = ManyToOne(
        "Lot",
        related_name="unbuild_orders",
        description="Lot/Serial Number",
        on_delete="SET NULL",
        calculate="compute_from_order",
        store=True,
        readonly=False,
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
        filter="Q(location_type='Storage')",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="unbuild_orders_dest",
        required=True,
        description="Destination Location",
        on_delete="RESTRICT",
        hint="Where the recovered components go.",
        default=lambda self: self.get_default_location(),
        filter="Q(location_type='Storage')",
    )

    unbuild_date = Datetime(description="Unbuild Date")
    # Company scoping — derived from the location where the unbuild physically happens
    # (like Transfer/ScrapOrder). An unbuild belongs to its source location's company, not
    # the acting user's; deriving it makes a cross-company stamp impossible.
    company = ManyToOne(
        "Company",
        related_name="unbuild_orders",
        description="Company",
        on_delete="CASCADE",
        related_field="source_location__company",
    )

    async def get_default_location(self):
        env = env_ctx.get()
        company = await get_user_company(self)
        if company:
            warehouse = await get_model("Warehouse").main_for_company(company.id)
            if warehouse:
                await warehouse.fetch_related("location_stock")
                return warehouse.location_stock
        return None

    @Model.calculate("id")
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"UB-{str(record.id).zfill(5)}"

    async def create(cls, records):
        result = await super().create(records)
        for ub in result:
            await ub.compute_name()
            await ub.update(name=ub.name)
        return result

    # =========================================================================
    # RESOLVED FROM THE ORDER, ELSE FROM THE PRODUCT
    # =========================================================================

    async def _load_order_and_product(self):
        await self.fetch_related(
            "manufacturing_order",
            "manufacturing_order__product_variant",
            "manufacturing_order__product_variant__product",
            "manufacturing_order__bom",
            "manufacturing_order__lot",
            "manufacturing_order__uom",
            "product",
            "product__uom",
            "product_variant",
        )

    def _source_order(self):
        """The named manufacturing order, when it built THIS product — taking apart what
        one order built, that order already says which combination, bill, unit and lot."""
        order = self.manufacturing_order
        if not order or not order.product_variant:
            return None
        if self.product and order.product_variant.product_id != self.product.id:
            return None
        return order

    @Model.calculate("manufacturing_order")
    async def compute_from_order(self):
        """Choosing the order names the product and the lot it was built under. With no
        order, what was chosen stands."""
        await self._load_order_and_product()
        for unbuild in self:
            order = unbuild.manufacturing_order
            unbuild.product = (
                order.product_variant.product if order and order.product_variant
                else unbuild.product
            )
            unbuild.lot = order.lot if order and order.lot else unbuild.lot

    @Model.calculate("manufacturing_order")
    async def compute_quantity(self):
        """Naming an order proposes the whole of what it has left to take apart — what it
        produced less earlier unbuilds (`ManufacturingOrder.unbuildable_quantities`, the
        same answer the over-unbuild check holds it to). With no order, one unit, or what
        was already typed."""
        await self.fetch_related("manufacturing_order")
        remaining = await get_model("ManufacturingOrder").unbuildable_quantities(
            [unbuild.manufacturing_order for unbuild in self]
        )
        for unbuild in self:
            order = unbuild.manufacturing_order
            if order and order.id in remaining:
                unbuild.quantity = max(remaining[order.id], 0.0)
            else:
                unbuild.quantity = unbuild.quantity if unbuild.quantity > 0 else 1.0

    @Model.calculate("product", "manufacturing_order")
    async def compute_from_product(self):
        """The combination and unit: the order's, when it built this product; else the
        product's first active variant and its own unit. Cleared with the product — kept
        after it they describe an unbuild of something the order no longer names."""
        await self._load_order_and_product()
        unbuilds = list(self)
        if not unbuilds:
            return
        product_ids = sorted({u.product.id for u in unbuilds if u.product})
        first_variant = {}
        if product_ids:
            for variant in await get_model("ProductVariant").filter(
                product__in=product_ids, active=True
            ).all():
                first_variant.setdefault(variant.product_id, variant)
        for unbuild in unbuilds:
            product = unbuild.product
            if not product:
                unbuild.product_variant = None
                unbuild.uom = None
                continue
            order = unbuild._source_order()
            if order:
                unbuild.product_variant = order.product_variant
                unbuild.uom = order.uom or product.uom or unbuild.uom
                continue
            current = unbuild.product_variant
            unbuild.product_variant = (
                current if current and current.product_id == product.id
                else first_variant.get(product.id)
            )
            unbuild.uom = product.uom or unbuild.uom

    @Model.calculate("product", "product_variant", "manufacturing_order")
    async def compute_bom(self):
        """The bill the order built with, when it built this combination; else the
        product's production bill (`Bom.find_production_bom`, the one resolver — asked once
        per distinct combination on the page). Re-resolved on a cleared variant too: the
        product-level bill is the right answer then."""
        await self._load_order_and_product()
        Bom = get_model("Bom")
        boms = {}
        for unbuild in self:
            product = unbuild.product
            if not product:
                unbuild.bom = None
                continue
            order = unbuild._source_order()
            variant = unbuild.product_variant
            if order and variant and order.product_variant.id == variant.id and order.bom:
                unbuild.bom = order.bom
                continue
            key = (product.id, variant.id if variant else None)
            if key not in boms:
                boms[key] = await Bom.find_production_bom(product=product, product_variant=variant)
            unbuild.bom = boms[key]

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity) <= 0:
            raise UserError("Quantity must be greater than zero.")

    @Model.validate("manufacturing_order", "product", "product_variant", "bom", "uom", "lot", "quantity")
    async def validate_matches_order(self):
        """An unbuild that names the order it takes apart takes apart what THAT order built:
        its product, combination, bill and unit, a lot it produced, and no more than it
        produced less what has already been unbuilt from it. The form draws those fields
        read-only once an order is named; this is the guarantee on every other path, and
        what stops one order being unbuilt again and again."""
        if not self.manufacturing_order_id or self.state != "Draft":
            return
        await self._load_order_and_product()
        order = self.manufacturing_order
        if not order.product_variant:
            return
        expected = {
            "product": order.product_variant.product_id,
            "product_variant": order.product_variant_id,
            "bom": order.bom_id,
            "uom": order.uom_id,
        }
        actual = {
            "product": self.product_id,
            "product_variant": self.product_variant_id,
            "bom": self.bom_id,
            "uom": self.uom_id,
        }
        # A blank is not a contradiction (a unit left blank is the product's own, and the
        # computes fill what the caller omitted); a DIFFERENT value is.
        differ = [name for name, value in expected.items() if value and actual[name] and actual[name] != value]
        if differ:
            raise UserError(
                t(
                    "This unbuild takes apart {order}, so its {fields} must be the order's.",
                    order=order.name,
                    fields=", ".join(field_labels(get_model("UnbuildOrder"), differ)),
                )
            )

        if self.lot_id:
            if self.lot_id not in await order.produced_lot_ids():
                raise UserError(
                    t(
                        "{order} did not produce this {field}. Choose one of the lots or serial "
                        "numbers it produced.",
                        order=order.name,
                        field=field_label(get_model("UnbuildOrder"), "lot"),
                    )
                )

        # This unbuild is still Draft, so it is not among the Done ones counted.
        remaining = (await get_model("ManufacturingOrder").unbuildable_quantities([order]))[order.id]
        unbuilt = order.qty_produced - remaining
        await order.fetch_related("uom")
        rounding = (order.uom.rounding if order.uom else None) or 1e-6
        if self.quantity - remaining > rounding / 2:
            raise UserError(
                t(
                    "{order} has {remaining} left to take apart — it produced {produced} and "
                    "{unbuilt} has already been unbuilt.",
                    order=order.name,
                    remaining=round_float(max(remaining, 0.0), rounding=rounding),
                    produced=round_float(order.qty_produced, rounding=rounding),
                    unbuilt=round_float(unbuilt, rounding=rounding),
                )
            )

    @Model.validate("bom")
    async def validate_bom_is_producible(self):
        """Unbuilding takes a built unit apart, so the bill has to be a production bill —
        i.e. its product is not a kit. A kit was never assembled in the first place; its
        components never stopped being separate."""
        if not self.bom_id:
            return
        await self.fetch_related("bom", "bom__product")
        if self.bom.product and self.bom.product.is_kit:
            raise UserError(
                t(
                    "'{product}' is a kit — it is never assembled, so there is nothing to "
                    "take apart. Its components are stocked separately already.",
                    product=self.bom.product.name,
                )
            )

    async def report_unbuild_data(self):
        """Computed data for the printed unbuild order.

        The recovered components are not stored on the order — they are the BOM
        components produced back into stock when the unbuild runs, scaled by the
        unbuild quantity (mirrors `action_unbuild`). The lot/serial columns are
        gated on the inventory lot-tracking setting so they appear only when the
        site tracks lots.
        """
        await self.fetch_related("bom")
        components = []
        if self.bom:
            bom_qty = self.bom.quantity or 1.0
            ratio = (self.quantity or 1.0) / bom_qty
            for line, component in await self.bom.lines_for(self.product_variant_id):
                # What an order for this quantity consumed, so it is what comes back.
                qty = line.required_qty(ratio)
                components.append(
                    {
                        "component": component.display_name,
                        "quantity": qty,
                        "uom": line.uom.display_name if line.uom else None,
                        "is_byproduct": bool(line.is_byproduct),
                    }
                )

        return {
            "components": components,
        }

    async def _recovered_component_lots(self, recovered):
        """{variant id: [(lot, qty), …]} for every lot- or serial-tracked component recovered.

        A tracked component cannot come back into stock without saying WHICH lot or serial
        it is, and the only honest answer is the one the original manufacturing order
        recorded when it consumed it. So the units are handed back to the lots that order
        consumed, in the order it consumed them; a serial comes back one unit per serial.
        Without the original order there is nothing to read that from, and guessing would
        put stock under a lot that was never in this unit — so it is refused, naming the
        field that answers it.
        """
        tracked = []
        for variant, qty in recovered:
            await variant.fetch_related("product")
            if variant.product.tracking in ("Lot", "Serial"):
                tracked.append((variant, qty))
        if not tracked:
            return {}

        if not self.manufacturing_order_id:
            await tracked[0][0].get_display_name()
            raise UserError(
                t(
                    "{component} is tracked by lot or serial number. Choose the {field} so "
                    "the recovered units go back to the lots it consumed.",
                    component=tracked[0][0].display_name,
                    field=field_label(get_model("UnbuildOrder"), "manufacturing_order"),
                )
            )

        await self.fetch_related("manufacturing_order")
        mo = self.manufacturing_order
        consumed = {}
        for lot, qty, variant, _uom in await mo.consumed_lots():
            consumed.setdefault(variant.id, []).append((lot, qty))

        result = {}
        for variant, qty in tracked:
            remaining = qty
            allocation = []
            for lot, available in consumed.get(variant.id, []):
                if remaining <= 1e-9:
                    break
                take = min(available, remaining)
                if variant.product.tracking == "Serial":
                    allocation.extend((lot, 1) for _ in range(int(round(take))))
                else:
                    allocation.append((lot, take))
                remaining -= take
            if remaining > 1e-9:
                await variant.get_display_name()
                raise UserError(
                    t(
                        "{order} did not consume enough {component} by lot or serial number "
                        "to recover from this unbuild.",
                        order=mo.name,
                        component=variant.display_name,
                    )
                )
            result[variant.id] = allocation
        return result

    async def _recovered_unit_costs(self, recovered, carried):
        """What each recovered component is valued at, out of the ``carried`` value of the
        product taken apart — ``({variant id: unit cost}, absorber)``.

        A Standard-costed component comes back at its standard (no unit cost: the move
        resolves it). The components carried at actual cost share what is left of the
        product's value, in proportion to what each would cost (its quantity when none has
        a cost); the largest share is the ``absorber`` that takes any rounding. When no
        component can carry the remainder — all of them are Standard, or the standards
        alone exceed what the product was worth — there is no absorber and the difference
        is the unbuild's production variance.
        """
        CostLayer = get_model("CostLayer")
        await self.fetch_related("company")
        standard_value = 0.0
        actual = []
        # Costs are the unbuild's company's own (a standard is set per company).
        with as_company(self.company.id if self.company else None):
            for variant, qty in recovered:
                unit_cost = await variant.get_cost_price() or 0.0
                if await CostLayer.carries_actual_cost(variant):
                    actual.append((variant, qty, qty * unit_cost))
                else:
                    standard_value += qty * unit_cost
        remainder = round(carried - standard_value, 2)
        if not actual or remainder <= 0:
            return {}, None
        weights = [expected for _v, _q, expected in actual]
        if sum(weights) <= 0:
            weights = [qty for _v, qty, _e in actual]
        total = sum(weights)
        unit_costs = {}
        absorber, largest = None, -1.0
        for (variant, qty, _expected), weight in zip(actual, weights):
            share = remainder * weight / total
            unit_costs[variant.id] = round(share / qty, 4) if qty else 0.0
            if share > largest:
                absorber, largest = variant, share
        return unit_costs, absorber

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

        await self.fetch_related(
            "product_variant",
            "bom",
            "lot",
            "source_location",
            "dest_location",
        )

        # Get the Production location OF THIS UNBUILD'S WAREHOUSE (via its source location).
        # Production locations are per-warehouse (Warehouse.location_production), so a global
        # first() returns another company's and the resulting moves cross companies.
        await self.fetch_related("source_location", "source_location__warehouse")
        warehouse = self.source_location.warehouse if self.source_location else None
        prod_loc = None
        if warehouse:
            await warehouse.fetch_related("location_production")
            prod_loc = warehouse.location_production
        # No "first Production location anywhere" fallback: that is another company's
        # location as often as not, and the layers taken there post in THAT company's books
        # while everything else about the unbuild is this one's.
        if not prod_loc:
            if self.source_location:
                await self.source_location.get_display_name()
            raise UserError(
                t(
                    "{location} is not in a warehouse with a production location, so there is "
                    "nowhere to take the product apart. Choose a {field} in a warehouse.",
                    location=self.source_location.display_name if self.source_location else "",
                    field=field_label(get_model("UnbuildOrder"), "source_location"),
                )
            )

        # 1. Consume the finished product: Source -> Production. Stock moves are counted in
        #    the product's own unit; the order may be written in another of its category.
        await self.fetch_related("uom", "product_variant__product__uom")
        finished_qty = self.quantity
        product_uom = self.product_variant.product.uom
        if self.uom and product_uom and self.uom.id != product_uom.id:
            finished_qty = await self.uom.convert(self.quantity, product_uom)
        CostLayer = get_model("CostLayer")
        before = await CostLayer.filter(location=prod_loc.id).order_by("id DESC").first()
        await TransferMove.record(
            product_variant=self.product_variant,
            quantity=finished_qty,
            source_location=self.source_location,
            dest_location=prod_loc,
            move_type="Internal",
            lot=self.lot,
            origin=self.name,
        )
        # What the product brought into production — the value its components leave with.
        consumed_layers = await CostLayer.filter(
            location=prod_loc.id, id__gt=before.id if before else 0, quantity__gt=0
        ).all()
        carried = round(sum(layer.total_cost for layer in consumed_layers), 2)

        # 2. Produce components: Production -> Destination. The bill is written in ITS unit,
        #    so the unbuild quantity is measured in it before scaling — mixing the two once
        #    recovered a twelfth of a dozen-unit bill's components. By-products are skipped:
        #    they came OFF the line beside the product, they were never inside it.
        await self.bom.fetch_related("uom")
        bom_qty = self.bom.quantity or 1.0
        qty_in_bom_uom = self.quantity
        # A blank unit is the product's own — the one the form fills in.
        unbuild_uom = self.uom or product_uom
        if unbuild_uom and self.bom.uom and unbuild_uom.id != self.bom.uom.id:
            qty_in_bom_uom = await unbuild_uom.convert(self.quantity, self.bom.uom, round_result=False)
        ratio = qty_in_bom_uom / bom_qty

        recovered = []
        # The components THIS variant was built from: a line for another variant was never in
        # it, and a matched line recovers the variant's own component.
        for bom_line, component in await self.bom.lines_for(self.product_variant_id):
            if bom_line.is_byproduct:
                continue
            await component.fetch_related("product", "product__uom")
            # What an order for this quantity consumed (rounded up to a whole part where
            # the unit cannot be split), so unbuilding returns exactly that.
            component_qty = bom_line.required_qty(ratio)
            product_uom = component.product.uom
            if bom_line.uom and product_uom and bom_line.uom.id != product_uom.id:
                component_qty = await bom_line.uom.convert(component_qty, product_uom)
            if component_qty > 0:
                recovered.append((component, component_qty))

        unit_costs, absorber = await self._recovered_unit_costs(recovered, carried)
        last_layer = await CostLayer.filter().order_by("id DESC").first()
        output_after_id = last_layer.id if last_layer else 0
        lots_by_variant = await self._recovered_component_lots(recovered)
        for variant, component_qty in recovered:
            for lot, qty in lots_by_variant.get(variant.id) or [(None, component_qty)]:
                await TransferMove.record(
                    product_variant=variant,
                    quantity=qty,
                    source_location=prod_loc,
                    dest_location=self.dest_location,
                    move_type="Internal",
                    lot=lot,
                    origin=self.name,
                    unit_cost=unit_costs.get(variant.id),
                )

        # 3. Close the unbuild at production, exactly as a production run is closed: the
        #    product taken apart is used up and the components recovered were received
        #    there, so production is left holding nothing. Whatever the components could
        #    not carry is the production variance (`CostLayer.settle_production_run`).
        await CostLayer.settle_production_run(
            prod_loc, consumed_layers, output_after_id, absorber, reference=self.name,
        )

        await self.update(
            state="Done",
            unbuild_date=utc_now(),
        )
