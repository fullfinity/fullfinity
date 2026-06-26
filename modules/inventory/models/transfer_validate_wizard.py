from fullfinity.engine.base import *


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

    async def _default_get(cls, context: dict = None) -> dict:
        """Populate defaults from the active transfer."""
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        transfer_id = context.get("active_id") or context.get("default_transfer")
        if not transfer_id:
            return defaults

        env = env_ctx.get()
        transfer = await get_model("Transfer").filter(id=transfer_id).prefetch_related("lines").first()
        if not transfer:
            return defaults

        defaults["transfer"] = transfer_id
        defaults["transfer_name"] = transfer.name or ""
        defaults["lines_count"] = len(transfer.lines) if transfer.lines else 0

        return defaults

    async def action_mark_all_done(self):
        """Set done_qty = planned_qty for all lines and validate the transfer."""
        if not self.transfer:
            raise UserError("No transfer selected.")

        await self.fetch_related("transfer")
        transfer = self.transfer
        await transfer.fetch_related("lines")

        # Mark all lines as done
        for line in transfer.lines or []:
            if line.done_qty < line.planned_qty:
                line.done_qty = line.planned_qty
                await line.save()

        # Now call the original validate action
        # Use context flag to skip the wizard check
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        return {"type": "close", "reload": True}
