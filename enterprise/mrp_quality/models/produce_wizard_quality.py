from fullfinity.engine.base import *
from fullfinity.engine.middleware import get_param


class ProduceWizardQuality(Model):
    """Final gate at MO completion: ``ProduceWizard.action_produce`` is the real
    MO-completion seam (it sets the MO to Done). Block producing while any mandatory Block
    quality check for the order's work orders is still unresolved/failed and not overridden —
    the in-process gate on the work order opens the inspection wizard; this is the backstop so
    the order can't be closed around it."""

    __inherit__ = "ProduceWizard"

    async def action_produce(self):
        if (await get_param("mrp_use_quality")) == "true":
            await self.fetch_related("manufacturing_order")
            mo = self.manufacturing_order
            if mo:
                QC = get_model("QualityCheck")
                blocked = await QC.filter(
                    manufacturing_order=mo.id,
                    is_mandatory=True,
                    overridden=False,
                    gate_policy="Block",
                    state__in=["To Do", "Fail"],
                ).exists()
                if blocked:
                    raise UserError(
                        "Mandatory quality checks for this order have not passed. Complete "
                        "the work-order inspections (or override them) before producing."
                    )
        return await super().action_produce()
