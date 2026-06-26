from fullfinity.engine.base import *

# States a work order can be acted on from the floor (i.e. not finished/cancelled).
_OPEN_WO_STATES = ["Pending", "Ready", "In Progress", "Paused"]


class Shopfloor(Model):
    """Backend-for-frontend for the shop-floor operator kiosk.

    Holds no data of its own — every method reads/drives the existing manufacturing
    models (WorkCenter, WorkOrder, ManufacturingOrder, ProduceWizard, ScrapOrder).
    The kiosk is pure UI: these wrappers only delegate to methods that already exist,
    so an uninstalled kiosk leaves manufacturing behaving exactly as before.
    """

    _transient = True
    _verbose_name = "Shop Floor"

    # =========================================================================
    # READ — what the kiosk renders
    # =========================================================================

    async def ui_work_centers(self):
        """The work centers an operator can pick, each with a live count of its open
        work orders so the chooser shows where work is waiting."""
        WorkCenter = get_model("WorkCenter")
        WorkOrder = get_model("WorkOrder")

        out = []
        for wc in await WorkCenter.filter(active=True).order_by("sequence ASC", "name ASC").all():
            counts = {"Ready": 0, "In Progress": 0, "Paused": 0, "Pending": 0}
            wos = await WorkOrder.filter(work_center=wc.id, state__in=_OPEN_WO_STATES).all()
            for wo in wos:
                counts[wo.state] = counts.get(wo.state, 0) + 1
            out.append(
                {
                    "id": wc.id,
                    "name": wc.name,
                    "code": wc.code or "",
                    "ready": counts["Ready"],
                    "in_progress": counts["In Progress"],
                    "paused": counts["Paused"],
                    "pending": counts["Pending"],
                    "open_total": len(wos),
                }
            )
        return out

    async def _wo_dict(self, wo):
        """Serialize one work order into the flat shape the kiosk needs."""
        await wo.fetch_related("manufacturing_order", "product", "uom")
        mo = wo.manufacturing_order
        product = wo.product

        mo_quantity = (mo.quantity or 0) if mo else 0
        mo_qty_produced = (mo.qty_produced or 0) if mo else 0
        tracking = "None"
        if mo:
            await mo.fetch_related("product_variant")
            if mo.product_variant:
                await mo.product_variant.fetch_related("product")
                if mo.product_variant.product:
                    tracking = mo.product_variant.product.tracking or "None"

        return {
            "id": wo.id,
            "name": wo.name,
            "sequence": wo.sequence,
            "state": wo.state,
            "is_working": wo.is_working,
            "quantity": wo.quantity or 0,
            "qty_produced": wo.qty_produced or 0,
            "uom": wo.uom.name if wo.uom else "",
            "expected_duration": wo.expected_duration or 0,
            "actual_duration": wo.actual_duration or 0,
            "note": wo.note or "",
            "product": product.name if product else "",
            "mo_id": mo.id if mo else None,
            "mo_name": wo.mo_name or "",
            "mo_state": mo.state if mo else "",
            "mo_quantity": mo_quantity,
            "mo_qty_produced": mo_qty_produced,
            "mo_remaining": max(0.0, mo_quantity - mo_qty_produced),
            "product_tracking": tracking,
        }

    async def ui_work_orders(self, work_center_id):
        """The open work orders at a work center, in run order. Each row carries the
        MO context the kiosk needs to offer 'record production' on completion."""
        WorkOrder = get_model("WorkOrder")
        wos = (
            await WorkOrder.filter(work_center=work_center_id, state__in=_OPEN_WO_STATES)
            .order_by("manufacturing_order ASC", "sequence ASC")
            .all()
        )
        # The last (highest-sequence) open WO of an MO is the one whose completion
        # finishes the route — the kiosk surfaces "produce" there.
        last_seq_by_mo = {}
        for wo in wos:
            mo_id = wo.manufacturing_order_id
            if wo.sequence > last_seq_by_mo.get(mo_id, -1):
                last_seq_by_mo[mo_id] = wo.sequence

        out = []
        for wo in wos:
            row = await self._wo_dict(wo)
            row["is_last"] = wo.sequence == last_seq_by_mo.get(wo.manufacturing_order_id)
            out.append(row)
        return out

    # =========================================================================
    # WRITE — drive the existing work-order state machine
    # =========================================================================

    async def _act(self, work_order_id, method_name):
        WorkOrder = get_model("WorkOrder")
        wo = await WorkOrder.filter(id=work_order_id).first()
        if not wo:
            raise MissingError(f"Work order {work_order_id} not found.")
        method = {
            "action_start": wo.action_start,
            "action_pause": wo.action_pause,
            "action_resume": wo.action_resume,
            "action_done": wo.action_done,
        }[method_name]
        await method()
        fresh = await WorkOrder.filter(id=work_order_id).first()
        return await self._wo_dict(fresh)

    async def ui_start(self, work_order_id):
        return await self._act(work_order_id, "action_start")

    async def ui_pause(self, work_order_id):
        return await self._act(work_order_id, "action_pause")

    async def ui_resume(self, work_order_id):
        return await self._act(work_order_id, "action_resume")

    async def ui_done(self, work_order_id):
        return await self._act(work_order_id, "action_done")

    # =========================================================================
    # RECORD — produced and scrapped quantities on completion
    # =========================================================================

    async def ui_produce(self, work_order_id, quantity=None, lot_name=None, serial_prefix=None):
        """Record finished goods for the work order's MO by running the existing
        produce wizard — the real MO-completion seam (it consumes components, books
        finished stock, completes the remaining work orders, and sets the MO Done)."""
        WorkOrder = get_model("WorkOrder")
        wo = await WorkOrder.filter(id=work_order_id).first()
        if not wo:
            raise MissingError(f"Work order {work_order_id} not found.")
        await wo.fetch_related("manufacturing_order")
        mo = wo.manufacturing_order
        if not mo:
            raise UserError("This work order is not linked to a manufacturing order.")

        remaining = (mo.quantity or 0) - (mo.qty_produced or 0)
        qty = quantity if quantity is not None else remaining

        # ProduceWizard is transient (no DB table) — instantiate it in-memory via
        # .new() like the UI does; .create() would attempt a DB insert and fail.
        ProduceWizard = get_model("ProduceWizard")
        vals = {"manufacturing_order": mo.id, "quantity": qty}
        if lot_name:
            vals["lot_name"] = lot_name
        if serial_prefix:
            vals["serial_prefix"] = serial_prefix
        wizard = await ProduceWizard.new(vals)
        await wizard.action_produce()
        return {"ok": True}

    async def ui_scrap(self, work_order_id, quantity=1.0, reason="Defective"):
        """Scrap defective units off the floor by validating a ScrapOrder against the
        MO's production location — reuses the engine's scrap path (stock move + cost)."""
        WorkOrder = get_model("WorkOrder")
        wo = await WorkOrder.filter(id=work_order_id).first()
        if not wo:
            raise MissingError(f"Work order {work_order_id} not found.")
        await wo.fetch_related("manufacturing_order")
        mo = wo.manufacturing_order
        if not mo:
            raise UserError("This work order is not linked to a manufacturing order.")

        await mo.fetch_related("product_variant", "production_location")
        if not mo.product_variant:
            raise UserError("The manufacturing order has no product to scrap.")
        await mo.product_variant.fetch_related("product")
        product = mo.product_variant.product
        uom = None
        if product:
            await product.fetch_related("uom")
            uom = product.uom

        ScrapOrder = get_model("ScrapOrder")
        scrap = await ScrapOrder.create(
            product_variant=mo.product_variant.id,
            quantity=quantity,
            uom=uom.id if uom else None,
            source_location=mo.production_location.id if mo.production_location else None,
            reason=reason,
            manufacturing_order=mo.id,
        )
        await scrap.action_validate()
        return {"ok": True, "scrap": scrap.name}
