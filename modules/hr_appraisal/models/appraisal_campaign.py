# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class AppraisalCampaign(Model):
    """A review cycle — a period and a template applied to a set of employees.
    Appraisals can reference their campaign, or stand alone."""

    _verbose_name = "Appraisal Campaign"
    _order_by = ["date_from DESC", "name ASC"]
    # A closed campaign is a finished review cycle, kept as it ran.
    _controlled_edits = [{
        "id": "campaign_closed",
        "condition": "Q(state='Closed')",
        "exclusions": ["state"],
        "message": "This campaign is closed. Start a new campaign for the next review cycle.",
    }]

    name = Char(max_length=255, required=True, description="Campaign")
    date_from = Date(default=lambda self: company_today(), description="From")
    date_to = Date(description="To")
    template = ManyToOne(
        "EvaluationTemplate",
        related_name="campaigns",
        on_delete="SET NULL",
        description="Evaluation Template",
    )
    state = Selection(
        choices=["Draft", "Running", "Closed"],
        default="Draft",
        description="Status",
    )
    company = ManyToOne(
        "Company",
        related_name="appraisal_campaigns",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )

    @Model.method
    async def action_start(cls, records):
        """Open the review cycle. Its appraisals can be created in any status; this is the
        planner's statement that the cycle is under way."""
        for record in records:
            if record.state != "Draft":
                raise UserError(t("Only a draft campaign can be started."))
        await cls.update(records, state="Running")

    @Model.method
    async def action_close(cls, records):
        for record in records:
            if record.state != "Running":
                raise UserError(t("Only a running campaign can be closed."))
        await cls.update(records, state="Closed")

