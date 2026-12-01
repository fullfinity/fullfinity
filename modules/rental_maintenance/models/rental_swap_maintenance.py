# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RentalSwapWizardMaintenance(Model):
    """A unit swapped out of a rental for a fault can go straight to maintenance."""

    __inherit__ = "RentalSwapWizard"

    send_to_maintenance = Boolean(
        default=False,
        description="Send to Maintenance",
        hint="Raise a corrective maintenance request for the unit coming back. It is not "
        "available to rent until the work is done.",
    )
    equipment = ManyToOne(
        "Equipment",
        related_name="rental_swap_wizards",
        description="Equipment",
        on_delete="SET NULL",
        filter="Q(rental_variant=product_variant) & Q(state__neq='Scrapped')",
        hint="The equipment record of the unit coming back.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        defaults.setdefault("send_to_maintenance", False)
        defaults.setdefault("equipment", None)
        line = defaults.get("rental_line")
        if line and line.product_variant_id:
            # Only a proposal, made for whoever opens the swap — who need not be a
            # maintenance user (the choice itself is offered to those who are).
            with elevate():
                fleet = await get_model("Equipment").filter(
                    rental_variant=line.product_variant_id, state="Operational"
                ).limit(2).all()
            if len(fleet) == 1:
                # One unit of the item on record: it is the one coming back.
                defaults["equipment"] = fleet[0]
        return defaults

    async def _record_swap(self, order, line):
        result = await super()._record_swap(order, line)
        if self.send_to_maintenance:
            await self._raise_maintenance_request(order, line)
        return result

    async def _raise_maintenance_request(self, order, line):
        if not self.equipment:
            raise UserError(t("Choose the equipment record of the unit to send to maintenance."))
        await line.fetch_related("product_variant")
        reason = self.note or ""
        # A trusted consequence of the swap: the rental agent need not be a maintenance user.
        with elevate():
            await get_model("MaintenanceRequest").create(
                name=t("Swapped out of {order}: {item}", order=order.name, item=line.product_variant.name),
                equipment=self.equipment.id,
                maintenance_type="Corrective",
                description=t("Came back {condition} from {order}. {reason}",
                              condition=t(self.return_condition or "Damaged"), order=order.name,
                              reason=reason).strip(),
            )
