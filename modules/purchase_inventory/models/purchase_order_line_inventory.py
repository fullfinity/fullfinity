# SPDX-License-Identifier: Apache-2.0
import math

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


def _quantity_from_packs(packaging, packs):
    """Units in `packs` of `packaging` — the one multiplication every path uses."""
    return (packaging.qty if packaging.qty else 1.0) * packs


class PurchaseOrderLineInventory(Model):
    """Extension of PurchaseOrderLine to add inventory/receipt tracking."""

    __inherit__ = "PurchaseOrderLine"

    # === Quantity Tracking ===
    # Note: move_lines OneToMany is automatically created by TransferLinePurchase.purchase_line ManyToOne
    qty_received = Float(
        description="Received",
        default=0.0,
        calculate="compute_qty_received",
        store=True,
        precision="uom__rounding",
        suffix_field="uom",
    )
    # With inventory installed the line has two axes — received and billed — so
    # the indicator is redeclared here to put receipts on the headline, the way the
    # sales grid leads with delivery. Redeclaring replaces the base Field, so the
    # compute below is the one that runs; it still takes the billing wording from
    # PurchaseOrderLine._billing_progress rather than restating it.
    fulfillment_summary = JSON(
        calculate="compute_fulfillment_summary",
        store=False,
        description="Fulfillment Summary",
        hint="Received / to receive / billed / to bill breakdown for this line.",
    )

    # === Packaging (ordering in packs) ===
    # Vendors quote and ship in packs — "10 cartons", not "480 units". The pack is
    # an entry convenience over `quantity`, which stays the contract: picking a pack
    # multiplies out to units, and typing units divides back to packs (fractional
    # packs are allowed — a pack level is not an order multiple).
    packaging = ManyToOne(
        "ProductPackaging",
        related_name="purchase_order_lines",
        description="Packaging",
        on_delete="SET NULL",
        hint="Order in packs (e.g. Carton of 48). The quantity follows the pack size.",
        filter="Q(product__variants=product_variant) & (Q(product_variant__isnull=True) | Q(product_variant=product_variant))",
    )
    packaging_qty = Float(
        precision=3,
        description="Packs",
        hint="Number of packs. Quantity = packs × pack size.",
        # A count of PACKS — no unit after it. The Packaging cell beside it names the pack,
        # and the product's unit belongs to the quantity this multiplies out to.
        calculate="compute_pack_quantities",
        store=True,
        readonly=False,
    )

    # Whether this line's product actually offers a pack level, surfaced on the row so
    # the grid's per-row rules can read it — a M2O serializes only {id, name}, so a rule
    # cannot reach `product_variant__product__packagings` on its own. Non-stored: it
    # follows the product's packaging list, which is master data that moves on its own.
    has_packagings = Boolean(
        default=False,
        calculate="compute_has_packagings",
        store=False,
        description="Has Packagings",
        hint="The product offers at least one packaging.",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    async def _returnable_ledgers(self, exclude_return_id=None):
        """Widen the base (billed-only) returnable basis to also cover stock that was
        received but not yet billed — those goods can still be sent back.

        `qty_received` is the signed move ledger (receipts add, shipped returns
        subtract), so a return that has already left the warehouse has netted itself out
        of it; only returns still sitting in the warehouse are pending against it."""
        ledgers = await super()._returnable_ledgers(exclude_return_id)
        ledgers.append(
            (self.qty_received, await self._pending_shipment_returns(exclude_return_id))
        )
        return ledgers

    async def _pending_shipment_returns(self, exclude_return_id=None):
        """Live return quantity whose goods haven't physically gone back yet."""
        # Whether the return has settled is read off its shipment (Inventory), which the
        # person returning may not be able to read; skipped silently, it would then
        # raise "not fetched". A quantity is computed from it, nothing is shown.
        with elevate():
            await self.fetch_related(
                "return_lines", "return_lines__purchase_return", "return_lines__purchase_return__shipment"
            )
        pending = 0.0
        for rl in self._live_return_lines(exclude_return_id):
            shipment = rl.purchase_return.shipment
            if shipment and shipment.state == "Done":
                continue
            pending += rl.quantity
        return pending

    async def received_lot_quantities(self):
        """``{(variant_id, Lot): qty}`` still held from this line, per lot.

        The same signed read of the move ledger as `qty_received`, only grouped by lot:
        an inbound receipt move adds, an outbound return-to-vendor move subtracts, so a
        lot already sent back drops out on its own and a serial can never be returned
        twice. Moves with no lot are skipped — there is no identity to carry.
        """
        await self.fetch_related(
            "move_lines",
            "move_lines__transfer",
            "move_lines__transfer__transfer_type",
            "move_lines__product_variant",
            "move_lines__lot",
        )
        balances = {}
        lots_by_key = {}
        for move in self.move_lines or []:
            transfer = move.transfer
            variant = move.product_variant
            lot = move.lot
            if not transfer or transfer.state != "Done" or not variant or not lot:
                continue
            direction = transfer.transfer_type.direction if transfer.transfer_type else None
            sign = -1.0 if direction == "Outbound" else 1.0
            key = (variant.id, lot.id)
            lots_by_key[key] = (variant.id, lot)
            balances[key] = balances.get(key, 0.0) + sign * move.done_qty
        return {lots_by_key[key]: qty for key, qty in balances.items() if qty > 0}

    async def billable_qty(self):
        """Override base purchase: a line billed on "Received Quantities" — its
        product's policy, or failing that its order's — may be billed for what the
        receipt ledger says arrived (`qty_received`), not for what was ordered.

        An order closed short (`PurchaseOrderInventory.action_close_short`) answers the
        same for every receivable line whatever its policy: what arrived is all the vendor
        will deliver, so it is all they may bill."""
        if await self.bill_policy() == "Received Quantities":
            return self.qty_received
        await self.fetch_related("order")
        if self.order.closed_short and await self.is_receivable():
            return self.qty_received
        return await super().billable_qty()

    async def is_receivable(self):
        """Whether goods arrive against this line — a stocked product or a kit — the same
        test the order's receipt status counts lines by."""
        await self.fetch_related("product_variant", "product_variant__product")
        product = self.product_variant.product if self.product_variant else None
        return bool(product and (product.track_inventory or product.is_kit))

    # Re-register compute_qty_to_bill with the extra `qty_received` dependency so
    # a line billed on receipt moves when a receipt posts. The logic is the base
    # compute's, unchanged — it already asks `billable_qty`, overridden above;
    # only the dependency list is wider. Restated rather than `super()`-called
    # for the reason given on PurchaseOrderInventory.compute_bill_status.
    @Model.calculate(
        "quantity",
        "qty_received",
        "qty_billed",
        "order__bill_policy",
        "order__closed_short",
        "product_variant__product__bill_policy",
    )
    async def compute_qty_to_bill(self):
        for record in self:
            qty_to_bill = (await record.billable_qty()) - record.qty_billed
            record.qty_to_bill = max(0.0, qty_to_bill)

    @Model.calculate(
        "quantity", "qty_received", "qty_billed", "qty_to_bill", "display_type", "uom", "order_state",
        "product_variant__product__track_inventory", "product_variant__product__is_kit",
    )
    async def compute_fulfillment_summary(self):
        """Per-line receipt + billing progress, as one indicator payload.

        Two independent axes travel together on a purchase line — how much the
        vendor has delivered and how much they have billed — and both only start
        moving once the order is confirmed. They collapse into a single status
        (headline = receipt, secondary = billing) whose colour is the *least*
        advanced of the two, plus the raw quantities for the popover. Green is
        reserved for a line finished on BOTH axes; more received than ordered
        reads red, the same flag the sales side raises for an over-delivery.

        A line nothing is ever received against — a service, a product that does not track
        inventory, a description-only line — has no receipt axis, the same test
        `_create_receipts` applies. It keeps the billing-only indicator; a receipt headline
        there could only ever read "Nothing Received", however fully it was billed.
        """
        for record in self:
            if not record._shows_fulfillment():
                record.fulfillment_summary = None
                continue
            product = record.product_variant.product if record.product_variant else None
            if not (product and (product.track_inventory or product.is_kit)):
                record.fulfillment_summary = record._billing_summary()
                continue

            ordered = record.quantity
            received = record.qty_received
            to_receive = max(0.0, ordered - received)

            if received > ordered + 1e-9:
                status, color = "Over-received", "red"
            elif received <= 1e-9:
                status, color = "Nothing Received", "gray"
            elif to_receive > 1e-9:
                status, color = "Partially Received", "orange"
            else:
                status, color = "Received", "blue"

            bill_status, bill_rows = record._billing_progress()
            if status == "Received" and bill_status == "Billed":
                color = "green"

            record.fulfillment_summary = {
                "status": status,
                "color": color,
                "uom": record.uom.name if record.uom else None,
                "rows": [
                    {"label": "Ordered", "value": round(ordered, 2)},
                    {"label": "Received", "value": round(received, 2)},
                    {"label": "To receive", "value": round(to_receive, 2)},
                    {"divider": True, "label": bill_status},
                    *bill_rows,
                ],
            }

    @Model.calculate("move_lines", "move_lines__done_qty", "move_lines__transfer_state")
    async def compute_qty_received(self):
        """Compute *net* received quantity from stock moves.

        Received is a view of the move ledger, signed by direction: an inbound
        receipt move adds, an outbound *return-to-vendor* move subtracts. So a
        confirmed, shipped vendor return nets received down automatically — one
        ledger, floored at 0.

        For kit products, uses ratio-based computation:
        qty_received = floor(min(component_done / kit_component_qty)) across all components.

        For regular products, sums signed done_qty from completed transfer lines.
        """
        for record in self:
            await record.fetch_related("product_variant")
            if record.product_variant:
                await record.product_variant.fetch_related("product")
                product = record.product_variant.product
                if product and product.is_kit:
                    record.qty_received = await record._compute_kit_qty_received(product)
                    continue

            # Standard computation for non-kit products. Read the transfer directly
            # (not the non-stored transfer_state related field) so a just-validated
            # transfer's Done state and direction are seen.
            await record.fetch_related("move_lines__transfer", "move_lines__transfer__transfer_type")

            total_received = 0.0
            for move in record.move_lines or []:
                transfer = move.transfer
                if not transfer or transfer.state != "Done":
                    continue
                total_received += record._move_receipt_sign(move) * move.done_qty

            record.qty_received = max(0.0, total_received)

    def _move_receipt_sign(self, move):
        """+1 for an inbound receipt move, -1 for an outbound return-to-vendor move.

        A vendor return ships goods back out of stock (Outbound), so its done
        quantity nets received down. Everything else (Inbound receipts, and the
        Internal/unset fallback) counts as a receipt. Assumes move.transfer and
        move.transfer.transfer_type are prefetched.
        """
        transfer = move.transfer
        transfer_type = transfer.transfer_type if transfer else None
        if transfer_type and transfer_type.direction == "Outbound":
            return -1.0
        return 1.0

    async def _compute_kit_qty_received(self, product):
        """Compute received qty for a kit purchase line using component ratios.

        Uses recursive BOM flattening to handle nested kits. For each leaf
        component, calculates how many complete kits worth have been received,
        then takes the minimum across all components.
        """
        env = env_ctx.get()
        Bom = get_model("Bom")

        bom = await Bom.find_bom(product=product.id, product_variant=self.product_variant)

        if not bom:
            return 0.0

        components = await bom.get_flattened_components(self.product_variant)

        if not components:
            return 0.0

        await self.fetch_related(
            "move_lines", "move_lines__transfer", "move_lines__transfer__transfer_type"
        )

        # Build a map of component_variant_id -> net done_qty from move_lines.
        # Outbound return-to-vendor moves subtract, mirroring the standard signed
        # path so a returned kit component nets the kit's received count down.
        component_done = {}
        for move in self.move_lines or []:
            transfer = move.transfer
            if not transfer or transfer.state != "Done":
                continue
            await move.fetch_related("product_variant")
            vid = move.product_variant.id if move.product_variant else None
            if vid:
                signed = self._move_receipt_sign(move) * move.done_qty
                component_done[vid] = component_done.get(vid, 0) + signed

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

    # =========================================================================
    # PACKAGING
    # =========================================================================


    @Model.calculate("product_variant")
    async def compute_has_packagings(self):
        """One query for the whole grid, not one per line.

        A hundred-line order reading this per record would be a hundred counts on every
        read of the list, so the products are gathered once and asked together.
        """
        records = list(self)
        for record in records:
            record.has_packagings = False

        variants = [r.product_variant_id for r in records if r.product_variant_id]
        if not variants:
            return

        ProductVariant = get_model("ProductVariant")
        rows = await ProductVariant.filter(id__in=variants).all()
        product_by_variant = {v.id: v.product_id for v in rows}
        products = {pid for pid in product_by_variant.values() if pid}
        if not products:
            return

        ProductPackaging = get_model("ProductPackaging")
        packs = await ProductPackaging.filter(
            Q(product__in=list(products)) & Q(active=True)
        ).all()
        # A pack tied to another variant is not this line's to offer.
        offered = set()
        for pack in packs:
            offered.add((pack.product_id, pack.product_variant_id))

        for record in records:
            product_id = product_by_variant.get(record.product_variant_id)
            if not product_id:
                continue
            record.has_packagings = any(
                pid == product_id and (vid is None or vid == record.product_variant_id)
                for pid, vid in offered
            )

    @Model.calculate("packaging", "quantity")
    async def compute_pack_quantities(self):
        """The pack count follows the quantity, which is the contract — typing units divides
        back to packs (fractional packs are allowed: a pack level is not an order multiple).

        Not dependent on the pack COUNT: typing packs on the form multiplies out into the
        quantity (`on_purchase_packaging_change`), and that brings the count back here; a
        count given without a quantity anywhere else is multiplied out by `create` and
        `update` (`_quantity_from_packs`).
        """
        await self.fetch_related("packaging")
        for line in self:
            size = line.packaging.qty if line.packaging else 0.0
            line.packaging_qty = line.quantity / size if size else 0.0

    @Model.ui_effect("packaging", "packaging_qty")
    async def on_purchase_packaging_change(self):
        """Multiply the pack count out into the ordered quantity.

        Choosing a pack means ordering at least one of them — a picker that lands on a
        fraction of a pack makes the user type the number they already implied. The pack
        is a count of the product's own unit, so the line is put back on that unit first —
        otherwise 12 packs on a line left in Dozens would quietly mean 144 each. Re-prices
        through the base quantity effect so vendor price breaks see the real quantity —
        ordering "10 cartons" prices identically to 480 units.

        Still a form effect for the QUANTITY: the quantity is validated before an editable
        compute would run, so it cannot be derived that way; `create`/`update` give the
        other paths the same multiplication (`_quantity_from_packs`).
        """
        if not self.packaging:
            return
        await self.fetch_related("packaging")
        await self._align_uom_to_pack()
        packs = self.packaging_qty if self.packaging_qty >= 1.0 else 1.0
        self.packaging_qty = packs
        self.quantity = _quantity_from_packs(self.packaging, packs)
        await self.on_quantity_change()

    async def create(cls, records):
        """A line raised with a pack but no quantity of its own — through the API, an
        import — orders its pack count (one pack when none is given), as the form does."""
        Packaging = get_model("ProductPackaging")
        wanted = [r for r in records if r.get("packaging") and "quantity" not in r]
        ids = sorted({r["packaging"] if isinstance(r["packaging"], int) else r["packaging"].id
                      for r in wanted})
        packs_by_id = {p.id: p for p in await Packaging.filter(id__in=ids).all()} if ids else {}
        for record in wanted:
            ref = record["packaging"]
            packaging = packs_by_id.get(ref if isinstance(ref, int) else ref.id)
            if packaging:
                record["quantity"] = _quantity_from_packs(
                    packaging, record.get("packaging_qty") or 1.0
                )
        result = await super().create(records)
        # A request for quotation is supply on the Replenishment screen.
        await get_model("ReplenishmentNeed").queue_refresh({line.product_variant_id for line in result})
        return result

    async def delete(cls, records):
        variants = {line.product_variant_id for line in records}
        result = await super().delete(records)
        await get_model("ReplenishmentNeed").queue_refresh(variants)
        return result

    async def update(cls, records, **vals):
        """A pack count written without a quantity (the API, an import) orders that many
        packs — the quantity follows, as it does when the count is typed on the form."""
        result = await super().update(records, **vals)
        if "packaging_qty" in vals and "quantity" not in vals:
            await RecordList(list(records)).fetch_related("packaging")
            for line in records:
                if not line.packaging:
                    continue
                units = _quantity_from_packs(line.packaging, vals["packaging_qty"])
                if units != line.quantity:
                    await line.update(quantity=units, packaging_qty=vals["packaging_qty"])
        if {"quantity", "product_variant", "uom"} & set(vals):
            await get_model("ReplenishmentNeed").queue_refresh({line.product_variant_id for line in records})
        return result

    async def _align_uom_to_pack(self):
        """Put the line on the product's own unit, which is the unit a pack counts in."""
        if not self.product_variant_id:
            return
        await self.fetch_related("product_variant", "product_variant__product")
        product = self.product_variant.product
        if not product:
            return
        await product.fetch_related("uom")
        if product.uom and self.uom_id != product.uom.id:
            self.uom = product.uom

    @Model.ui_effect("product_variant")
    async def on_purchase_product_clear_packaging(self):
        """A pack level belongs to one product — it cannot survive a product change."""
        self.packaging = None
        self.packaging_qty = 0.0

    @Model.validate("packaging", "product_variant")
    async def validate_purchase_packaging_product(self):
        """The chosen pack must belong to this line's product (and variant, if it names one)."""
        if not self.packaging_id or not self.product_variant_id:
            return
        await self.fetch_related("packaging", "product_variant")
        if self.packaging.product_id != self.product_variant.product_id:
            raise ValidationError(
                t("Packaging '{name}' belongs to a different product.", name=self.packaging.name)
            )
        if self.packaging.product_variant_id and self.packaging.product_variant_id != self.product_variant_id:
            raise ValidationError(
                t("Packaging '{name}' belongs to a different variant.", name=self.packaging.name)
            )
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if product:
            await product.fetch_related("uom")
            if product.uom and self.uom_id and self.uom_id != product.uom.id:
                raise ValidationError(
                    t(
                        "A line ordered in packs is measured in {uom} — the unit the pack counts in.",
                        uom=product.uom.name,
                    )
                )
