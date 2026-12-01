# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class QualityAlert(Model):
    """A non-conformance / corrective-action record (NCR), raised from a failed check or
    manually. Can spawn a ``ScrapOrder`` as the disposition of the failed goods."""

    _verbose_name = "Quality Alert"
    _track = True
    _order_by = ["name DESC"]
    _collaborate = True
    _follow_fields = ["responsible"]
    # A solved or cancelled alert is the closed record of a non-conformance: its root cause,
    # corrective action and disposition are what an audit reads back, so they stop changing.
    # Both states are terminal (no action leaves them), so only `state` itself is excluded.
    _controlled_edits = [
        {
            "id": "closed",
            "condition": "Q(state__in=['Solved', 'Cancelled'])",
            "exclusions": ["state"],
            "message": "This alert is closed, so its findings stay as recorded. Add anything "
                       "learned since as a note in its discussion.",
        },
    ]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    title = Char(max_length=255, required=True, description="Title")
    state = Selection(
        choices=["New", "In Progress", "Solved", "Cancelled"],
        default="New",
        max_length=20,
        description="Status",
    )
    severity = Selection(
        choices=["Low", "Medium", "High", "Critical"],
        default="Medium",
        max_length=20,
        description="Severity",
    )

    check = ManyToOne(
        "QualityCheck",
        related_name="alerts",
        description="Source Check",
        on_delete="SET NULL",
    )
    # Derive the company from the source check (itself scoped via its location) so
    # alerts isolate per company; NULL only for a standalone alert with no check.
    company = ManyToOne(
        "Company",
        related_name="quality_alerts",
        description="Company",
        related_field="check__company",
        on_delete="CASCADE",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="quality_alerts",
        description="Transfer",
        on_delete="SET NULL",
    )
    product = ManyToOne(
        "Product",
        related_name="quality_alerts",
        description="Product",
        on_delete="SET NULL",
    )

    # The day the alert was solved — what the Overview's Alerts Solved counts by period.
    solved_date = Date(description="Solved On", readonly=True)

    root_cause = Text(description="Root Cause")
    corrective_action = Text(description="Corrective Action")
    responsible = ManyToOne(
        "User",
        related_name="quality_alerts",
        description="Responsible",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    team = ManyToOne(
        "QualityTeam",
        related_name="alerts",
        description="Team",
        default=lambda self: self._default_team(),
        on_delete="SET NULL",
    )

    async def _default_team(self):
        return await get_model("QualityTeam").resolve_default()

    # `id` declared: the reference IS the id (see QualityCheck.compute_name).
    @Model.calculate("id", "title")
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"QA-{str(record.id).zfill(5)}"

    async def create(cls, records):
        for record in records:
            if record.get("state") == "Solved" and not record.get("solved_date"):
                record["solved_date"] = await company_today()
        return await super().create(records)

    async def update(cls, records, **vals):
        """An alert that turns Solved dates itself (`solved_date`, DERIVED: the day it was
        closed), whichever path solves it — that is what the Overview counts by period."""
        if vals.get("state") == "Solved" and "solved_date" not in vals:
            vals["solved_date"] = await company_today()
        return await super().update(records, **vals)

    async def action_in_progress(self):
        self.state = "In Progress"
        await self.save()

    async def action_solve(self):
        self.state = "Solved"
        await self.save()

    async def action_cancel(self):
        self.state = "Cancelled"
        await self.save()

    async def action_scrap(self):
        """Scrap the failed goods. The check owns the disposition (it holds the product,
        lot, quantity and control location); this records the decision on it and delegates,
        so both entry points create exactly the same scrap order."""
        if not self.check:
            raise UserError("This alert has no source check to scrap from.")
        await self.fetch_related("check")
        await self.check.update(disposition="Scrap")
        await self.check.action_scrap()
        self.state = "In Progress"
        await self.save()
        return {"type": "close", "reload": True}
