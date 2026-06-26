from fullfinity.engine.base import *
from datetime import date


class Budget(Model):
    """A budget over a period, broken down by cost center. Each line compares its
    planned amount to the practical (actual) amount — the sum of the cost center's
    cost entries within the budget period."""

    _verbose_name = "Budget"
    _order_by = ["date_from DESC", "name ASC"]

    name = Char(max_length=255, required=True, description="Budget Name")
    date_from = Date(
        required=True,
        description="Start Date",
        default=lambda self: date.today().replace(month=1, day=1),
    )
    date_to = Date(
        required=True,
        description="End Date",
        default=lambda self: date.today().replace(month=12, day=31),
    )
    state = Selection(
        choices=["Draft", "Confirmed", "Done"],
        default="Draft",
        description="Status",
        clone=False,
    )
    company = ManyToOne(
        "Company",
        related_name="budgets",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    currency = ManyToOne("Currency", related_name="budgets", on_delete="RESTRICT", description="Currency")
    lines = OneToMany("BudgetLine", related_name="budget", description="Budget Lines")

    async def action_confirm(self):
        await self.update(state="Confirmed")

    async def action_done(self):
        await self.update(state="Done")

    async def action_draft(self):
        await self.update(state="Draft")


class BudgetLine(Model):
    _verbose_name = "Budget Line"

    budget = ManyToOne(
        "Budget",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="Budget",
    )
    cost_center = ManyToOne(
        "CostCenter",
        related_name="budget_lines",
        required=True,
        on_delete="RESTRICT",
        description="Cost Center",
    )
    planned_amount = Monetary(default=0.0, description="Planned")
    practical_amount = Monetary(
        default=0.0,
        store=False,
        calculate="compute_practical",
        description="Practical",
    )
    achievement = Float(
        default=0.0,
        store=False,
        calculate="compute_practical",
        description="Achievement (%)",
    )

    @Model.calculate("planned_amount", "cost_center", "budget")
    async def compute_practical(self):
        self.practical_amount = 0.0
        self.achievement = 0.0
        await self.fetch_related("cost_center", "budget")
        if not self.cost_center or not self.budget:
            return

        CostEntry = get_model("CostEntry")
        entries = await CostEntry.filter(
            cost_center=self.cost_center.id,
            date__gte=self.budget.date_from,
            date__lte=self.budget.date_to,
        ).all()
        practical = round(sum(e.amount or 0 for e in entries), 2)
        self.practical_amount = practical
        if self.planned_amount:
            self.achievement = round((practical / self.planned_amount) * 100, 1)
