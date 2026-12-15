# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._validation_result import forward_validation_result


class TransferValidateWizard(Model):
    """
    Wizard shown when validating a transfer without done quantities.
    Offers options to mark all items done or update quantities manually.
    """

    _transient = True
    _verbose_name = "Mark Transfer Done"

    transfer = ManyToOne(
        "Transfer",
        related_name="validate_wizards",
        required=True,
        on_delete="CASCADE",
    )

    # Display info
    transfer_name = Char(
        max_length=255,
        description="Transfer",
        readonly=True,
    )
    lines_count = Integer(
        description="Lines",
        readonly=True,
    )
    is_partial = Boolean(
        description="Is Partial",
        readonly=True,
        default=False,
        hint="True when marking every line done would still leave undelivered demand "
        "(an unreserved shortfall) that can flow into a backorder.",
    )
    create_backorder = Boolean(
        description="Create Backorder",
        default=True,
        hint="Create a backorder for the remaining quantity. Only applies when the "
        "transfer is partial.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Populate defaults from the active transfer."""
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        transfer_id = context.get("active_id") or context.get("default_transfer")
        if not transfer_id:
            return defaults

        transfer = (
            await get_model("Transfer")
            .filter(id=transfer_id)
            .prefetch_related("lines", "transfer_type", "plans")
            .first()
        )
        if not transfer:
            return defaults

        defaults["transfer"] = transfer_id
        defaults["transfer_name"] = transfer.name or ""
        defaults["lines_count"] = len(transfer.lines) if transfer.lines else 0

        # Show the backorder toggle only when the type's policy leaves the choice to
        # the user ("Ask") AND marking-all-done would leave a remainder. "Always"
        # auto-creates it and "Never" drops it, so neither needs a toggle here.
        policy = transfer.transfer_type.backorder_policy or "Ask"
        defaults["is_partial"] = policy == "Ask" and await transfer._shortfall_after_mark_all_done()

        return defaults

    async def action_mark_all_done(self):
        """Ship what is actually held, and validate the transfer.

        "All" means every line the warehouse can hand over: one holding a reservation, or
        one on a transfer that reserves nothing by policy and is picked directly. A line
        with no reservation on a RESERVING transfer is demand still waiting for stock —
        filling it in would tell the warehouse to ship goods it does not have, which fails
        at the move with "Insufficient stock". Left at zero it flows into the backorder,
        exactly as the same demand did when it had no row at all.
        """
        if not self.transfer:
            raise UserError("No transfer selected.")

        await self.fetch_related("transfer")
        transfer = self.transfer
        await transfer.fetch_related("lines", "transfer_type")
        # A transfer that never reserves has no claims to read — every line on it is the
        # pick list, and always was.
        #
        # Asked of the LINE, never restated here. Spelled out inline this missed receipts —
        # a receipt has a reservation policy like any other type and never reserves against
        # it, so every one of its lines looked like demand still waiting and Mark All Done
        # filled none of them, turning a fully received delivery into a backorder.
        # Which lines count, and for how much, is the line's own answer — the same one its
        # Picked tick gives, so marking all done and ticking every line agree.
        for line in transfer.lines or []:
            target = line.pick_quantity(transfer)
            if target > 0 and line.done_qty < target:
                line.done_qty = target
                await line.save()

        # Validate, carrying the backorder decision so action_validate does not
        # re-prompt. skip_validate_wizard guards the "nothing done" path.
        result = await transfer.with_ctx(
            skip_validate_wizard=True,
            create_backorder=bool(self.create_backorder),
        ).action_validate()

        return forward_validation_result(result)
