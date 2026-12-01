# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class HelpdeskTicketMergeWizard(Model):
    """Merge duplicate tickets into one.

    Opened by the Merge button on the selected tickets (or on one ticket, whose duplicates the
    agent then adds). The agent picks which ticket survives — the oldest by default, since that
    is the request the customer raised first — and the merge itself is
    `HelpdeskTicket.merge_tickets`, the one implementation."""

    _transient = True
    _verbose_name = "Merge Tickets"

    tickets = ManyToMany(
        "HelpdeskTicket",
        related_name="merge_wizards",
        through="FkHelpdeskticketmergewizardTicket",
        description="Tickets to Merge",
        hint="Every ticket here is merged into the ticket chosen below.",
        filter="Q(merged_into__isnull=True)",
        clone=False,
    )
    target = ManyToOne(
        "HelpdeskTicket",
        related_name="merge_wizard_targets",
        required=True,
        on_delete="CASCADE",
        description="Merge Into",
        hint="The ticket that stays open. The others are archived, and their conversation, files, followers and activities move here.",
        filter="Q(id__in=[tickets])",
    )

    async def _default_get(cls, context):
        defaults = await super()._default_get(context)
        context = context or {}
        ids = context.get("active_ids") or []
        if context.get("active_model") == "HelpdeskTicket" and ids:
            tickets = await cls._oldest_first(ids)
            if tickets:
                # A plain list of records, as the form serializes a picked set — the query's
                # recordset would serialize as ONE record and fail on its several ids.
                defaults["tickets"] = [ticket for ticket in tickets]
                defaults["target"] = tickets[0]
        return defaults

    async def _oldest_first(cls, ids):
        """The tickets in `ids`, the one raised first leading."""
        return await (
            get_model("HelpdeskTicket")
            .filter(id__in=list(ids))
            .order_by("created_date ASC", "id ASC")
            .all()
        )

    @Model.ui_effect("tickets")
    async def on_tickets_change(self):
        """Keep the surviving ticket one of the tickets being merged: when the agent removes
        it from the list, fall back to the oldest of those left."""
        ids = [ticket.id for ticket in (self.tickets or []) if ticket.id]
        if self.target and self.target.id in ids:
            return
        tickets = await self._oldest_first(ids) if ids else []
        self.target = tickets[0] if tickets else None

    async def action_merge(self):
        await self.fetch_related("tickets", "target")
        if not self.target:
            raise UserError(t("Choose the ticket to merge into."))
        others = [ticket for ticket in (self.tickets or []) if ticket.id != self.target.id]
        target = await get_model("HelpdeskTicket").filter(id=self.target.id).get()
        result = await target.merge_tickets(others)
        # The wizard's work is done: close it and refresh the view behind it, keeping the
        # merge's own report as the toast.
        return {**result, "close": True}
