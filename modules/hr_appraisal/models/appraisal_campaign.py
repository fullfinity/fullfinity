from fullfinity.engine.base import *
from datetime import date


class AppraisalCampaign(Model):
    """A review cycle — a period and a template applied to a set of employees.
    Appraisals can reference their campaign, or stand alone."""

    _verbose_name = "Appraisal Campaign"
    _order_by = ["date_from DESC", "name ASC"]

    name = Char(max_length=255, required=True, description="Campaign")
    date_from = Date(default=lambda self: date.today(), description="From")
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
    )
