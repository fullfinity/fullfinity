from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.middleware import get_param


class TransferQuality(Model):
    """Quality gate + check generation, layered onto ``Transfer.action_validate``.

    - **Generation** (after the move): when goods arrive at a control location
      (``dest_location`` matches a control point's ``control_location``), spawn a per-line
      ``QualityCheck`` for each matching control point that the frequency selects.
    - **Gate** (before the move): when goods are released *from* a control location
      (``source_location`` matches), an open mandatory check returns the inspection wizard;
      after inspection, lines whose mandatory Block check is still unresolved/failed are held
      (``done_qty`` 0) and fall to a backorder that stays in the control location.

    Inert when the ``quality`` feature gate is off, or when no control point binds the location.
    """

    __inherit__ = "Transfer"

    async def action_validate(self):
        if not await self._quality_enabled():
            return await super().action_validate()

        await self.fetch_related("lines", "source_location", "dest_location")

        # --- GATE: releasing from a control location ---
        if self.source_location_id and await self._is_control_location(self.source_location_id):
            pending = await self._open_checks_for_release()
            if pending and not (self._ctx or {}).get("quality_checks_done"):
                return {
                    "type": "wizard",
                    "model": "QualityCheckWizard",
                    "title": "Quality Inspection",
                    "ctx": {
                        "origin_model": "Transfer",
                        "origin_id": self.id,
                        "check_ids": [c.id for c in pending],
                    },
                }
            await self._hold_blocked_lines()

        result = await super().action_validate()

        # --- GENERATION: goods just arrived at a control location ---
        if self.dest_location_id and await self._is_control_location(self.dest_location_id):
            await self._generate_checks()

        return result

    async def _quality_finalize(self):
        """Protocol method the inspection wizard calls on the last check — re-run the gated
        transition, now that checks are recorded, with the bypass flag set."""
        await self.with_ctx(quality_checks_done=True).action_validate()

    # ------------------------------------------------------------------ helpers

    async def _quality_enabled(self):
        return (await get_param("quality_use_control")) == "true"

    async def _is_control_location(self, location_id):
        QCP = get_model("QualityControlPoint")
        return await QCP.filter(active=True, control_location=location_id).exists()

    async def _line_product_category(self, line):
        await line.fetch_related("product_variant", "product")
        product = line.product
        if not product and line.product_variant:
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
        product_id = product.id if product else None
        category_id = None
        if product:
            category_id = product.category_id
        return product, product_id, category_id

    async def _generate_checks(self):
        QCP = get_model("QualityControlPoint")
        QC = get_model("QualityCheck")
        points = await QCP.filter(active=True, control_location=self.dest_location_id).all()
        if not points:
            return
        for index, line in enumerate(self.lines or []):
            if (line.done_qty or 0) <= 0:
                continue
            product, product_id, category_id = await self._line_product_category(line)
            for point in points:
                if not point.matches_product(product_id, category_id):
                    continue
                if not point.should_generate(index):
                    continue
                exists = await QC.filter(
                    control_point=point.id, transfer_line=line.id
                ).exists()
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
                    "transfer": self.id,
                    "transfer_line": line.id,
                    "location": self.dest_location_id,
                    "product": product_id,
                    "product_variant": line.product_variant_id,
                    "lot": line.lot_id,
                }])

    async def _open_checks_for_release(self):
        """Open mandatory checks (To Do) for the goods being released from the control location."""
        QC = get_model("QualityCheck")
        pending = []
        for line in self.lines or []:
            query = QC.filter(
                location=self.source_location_id,
                product_variant=line.product_variant_id,
                is_mandatory=True,
                overridden=False,
                state="To Do",
            )
            if line.lot_id:
                query = query.filter(lot=line.lot_id)
            pending.extend(await query.all())
        return pending

    async def _hold_blocked_lines(self):
        """Hold any line whose mandatory Block check is unresolved or failed (and not
        overridden) — it stays behind as a backorder in the control location."""
        QC = get_model("QualityCheck")
        for line in self.lines or []:
            query = QC.filter(
                location=self.source_location_id,
                product_variant=line.product_variant_id,
                is_mandatory=True,
                overridden=False,
                gate_policy="Block",
                state__in=["To Do", "Fail"],
            )
            if line.lot_id:
                query = query.filter(lot=line.lot_id)
            if await query.exists() and (line.done_qty or 0) > 0:
                await line.update(done_qty=0)
