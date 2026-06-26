from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.context import env_ctx
from fullfinity.engine.middleware import get_param


class WorkOrderQuality(Model):
    """Manufacturing quality gate on the work order.

    - **Generation** on ``action_start``: spawn a ``QualityCheck`` for each active control point
      bound to this work order's operation or work center (matching the order's product).
    - **Gate** on ``action_done``: an open mandatory check returns the inspection wizard; a
      mandatory Block check that is still unresolved/failed (and not overridden) blocks
      completion. Disposition is scrap/rework or override — there is no backorder in manufacturing.

    Inert when the ``mrp_use_quality`` feature gate is off.
    """

    __inherit__ = "WorkOrder"

    async def action_start(self):
        result = await super().action_start()
        if await self._mrp_quality_enabled():
            await self._generate_quality_checks()
        return result

    async def action_done(self):
        if await self._mrp_quality_enabled() and not (self._ctx or {}).get("quality_checks_done"):
            QC = get_model("QualityCheck")
            todo = await QC.filter(
                work_order=self.id, is_mandatory=True, overridden=False, state="To Do"
            ).all()
            if todo:
                return {
                    "type": "wizard",
                    "model": "QualityCheckWizard",
                    "title": "Quality Inspection",
                    "ctx": {
                        "origin_model": "WorkOrder",
                        "origin_id": self.id,
                        "check_ids": [c.id for c in todo],
                    },
                }
        await self._enforce_quality_block()
        return await super().action_done()

    async def _quality_finalize(self):
        """Protocol method the inspection wizard calls on the last check."""
        await self.with_ctx(quality_checks_done=True).action_done()

    # ------------------------------------------------------------------ helpers

    async def _mrp_quality_enabled(self):
        return (await get_param("mrp_use_quality")) == "true"

    async def _enforce_quality_block(self):
        if not await self._mrp_quality_enabled():
            return
        QC = get_model("QualityCheck")
        blocked = await QC.filter(
            work_order=self.id,
            is_mandatory=True,
            overridden=False,
            gate_policy="Block",
            state__in=["To Do", "Fail"],
        ).exists()
        if blocked:
            raise UserError(
                "This work order has mandatory quality checks that have not passed. "
                "Pass or override them (or scrap/rework the unit) before completing."
            )

    async def _generate_quality_checks(self):
        await self.fetch_related("bom_operation", "work_center", "manufacturing_order")
        conditions = None
        if self.bom_operation_id:
            conditions = Q(operation=self.bom_operation_id)
        if self.work_center_id:
            wc = Q(work_center=self.work_center_id)
            conditions = wc if conditions is None else (conditions | wc)
        if conditions is None:
            return

        QCP = get_model("QualityControlPoint")
        QC = get_model("QualityCheck")
        points = await QCP.filter(active=True).filter(conditions).all()
        if not points:
            return

        product_variant_id = product_id = category_id = None
        mo = self.manufacturing_order
        if mo:
            await mo.fetch_related("product_variant")
            pv = mo.product_variant
            if pv:
                product_variant_id = pv.id
                await pv.fetch_related("product")
                if pv.product:
                    product_id = pv.product.id
                    category_id = pv.product.category_id

        for point in points:
            if not point.matches_product(product_id, category_id):
                continue
            if not point.should_generate(0):
                continue
            exists = await QC.filter(control_point=point.id, work_order=self.id).exists()
            if exists:
                continue
            await QC.create([{
                "control_point": point.id,
                "check_type": point.check_type,
                "is_mandatory": point.is_mandatory,
                "gate_policy": point.gate_policy,
                "tolerance_min": point.tolerance_min,
                "tolerance_max": point.tolerance_max,
                "instruction": point.instruction,
                "uom": point.uom_id,
                "work_order": self.id,
                "manufacturing_order": mo.id if mo else None,
                "product": product_id,
                "product_variant": product_variant_id,
            }])
