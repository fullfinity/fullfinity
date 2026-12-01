# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import date


async def _current_fiscal_year(edge):
    """The current fiscal year's first (`edge=0`) or last (`edge=1`) day for the company acted
    for. A budget covers the company's fiscal year, not January to December
    (`Configuration.fiscal_year`)."""
    bounds = await get_model("Configuration").fiscal_year(date.today())
    return bounds[edge]

class Budget(Model):
    """A budget over a period, broken down by dimension value (a department, a project…).
    Each line compares its planned amount to the practical (actual) amount within the budget
    period — what the value spent for a Cost line, what it earned for an Income line."""

    _verbose_name = "Budget"
    _order_by = ["date_from DESC", "name ASC"]

    # Confirmed locks the approved budget figures; Done keeps them frozen. The only writes
    # on an already-frozen record are the state transitions themselves (action_done:
    # Confirmed -> Done, action_draft: reopen to Draft), both non-elevated, so state is the
    # sole exclusion. All amount fields on lines are edited only while Draft.
    _controlled_edits = [{"rows": True, "exclusions": ["state"], "condition": "Q(state__in=['Confirmed','Done'])"}]
    _track = True
    _collaborate = True

    name = Char(max_length=255, required=True, description="Budget Name")
    date_from = Date(
        required=True,
        description="Start Date",
        default=lambda self: _current_fiscal_year(0),
    )
    date_to = Date(
        required=True,
        description="End Date",
        default=lambda self: _current_fiscal_year(1),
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
        required=True,
    )
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="budgets",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )
    lines = OneToMany("BudgetLine", related_name="budget", description="Budget Lines", clone=True)

    async def action_confirm(self):
        await self.update(state="Confirmed")

    async def action_done(self):
        await self.update(state="Done")

    async def action_draft(self):
        await self.update(state="Draft")


class BudgetLine(Model):
    _verbose_name = "Budget Line"
    _name_field = "dimension_value"

    budget = ManyToOne(
        "Budget",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="Budget",
    )
    dimension_value = ManyToOne(
        "DimensionValue",
        related_name="budget_lines",
        required=True,
        on_delete="RESTRICT",
        description="Dimension Value",
    )
    # Which way the line's money runs. A value's balance is income less costs, so a cost
    # center that only spends has a NEGATIVE balance — compared as-is against a positive
    # planned spend, every cost budget read as negative practical and negative achievement
    # (the demo's Engineering at −19.3%). The line says what it budgets, and both figures are
    # then positive in its own direction: spend for a Cost line, earnings for an Income one.
    kind = Selection(
        choices=["Cost", "Income"],
        default="Cost",
        required=True,
        description="Type",
        hint="Cost: planned spend, compared with what was spent. Income: planned earnings, "
        "compared with what was earned. Enter the planned amount as a positive figure either way.",
    )
    planned_amount = Monetary(default=0.0, description="Planned", currency_field="currency")
    practical_amount = Monetary(
        default=0.0,
        store=False,
        calculate="compute_practical",
        description="Practical",
        currency_field="currency",
    )
    # Currency the budgeted/actual amounts are in — the parent budget's.
    currency = ManyToOne(
        "Currency",
        related_name="budget_lines_currency",
        description="Currency",
        related_field="budget__currency",
        store=False,
        on_delete="SET NULL",
    )
    achievement = Float(
        default=0.0,
        store=False,
        calculate="compute_practical",
        description="Achievement (%)",
    )

    @Model.calculate("planned_amount", "dimension_value", "budget", "kind")
    async def compute_practical(self):
        DimensionValue = get_model("DimensionValue")
        for record in self:
            record.practical_amount = 0.0
            record.achievement = 0.0
            if not record.dimension_value or not record.budget:
                continue

            # Query-derived actuals for the tag within the budget period (no CostEntry ledger).
            balance = await DimensionValue.balance_between(
                record.dimension_value.id, record.budget.date_from, record.budget.date_to
            )
            # The balance is income less costs; a Cost line reads it the other way round, as
            # spend, so it compares like-signed with its planned amount.
            practical = balance if record.kind == "Income" else -balance
            record.practical_amount = practical
            if record.planned_amount:
                record.achievement = round((practical / record.planned_amount) * 100, 1)
