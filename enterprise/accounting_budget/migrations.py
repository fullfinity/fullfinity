# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Budget data migrations — hooks referenced by `data` ledger entries."""

# The shipped demo lines were always written as positive COST magnitudes, against a
# convention that read a positive planned amount as income — which is how the demo's cost
# centers came to show negative achievement. They are cost lines, whatever their sign.
async def budget_lines_say_their_direction(env):
    """`data` id=2: a budget line now says whether it budgets a Cost or Income, and its
    planned amount is positive in that direction.

    Before, one sign convention covered both — income less costs — so a cost budget was meant
    to be entered as a NEGATIVE planned amount. People did not reliably do that: a budget is
    naturally typed as a positive figure (the shipped demo did exactly that). So the sign of
    the planned amount alone cannot say what a line budgets. Decided in this order:

      * planned < 0                  -> Cost, planned made positive (the old convention).
      * planned > 0, the tag's actuals in the period net to SPEND   -> Cost.
      * planned > 0, the tag's actuals in the period net to INCOME  -> Income.
      * planned > 0, no actuals yet  -> Cost (the field's default; most budgets are cost
        budgets, and a person reads "planned 5,000" as an amount to spend).

    The actuals come from the same `DimensionValue.balance_between` the Practical column uses,
    so the migration reads the ledger exactly as the budget will. Runs once per database.
    """
    from fullfinity.engine.base import elevate, get_model

    with elevate():
        DimensionValue = get_model("DimensionValue")
        lines = await get_model("BudgetLine").filter().prefetch_related("budget").all()
        for line in lines:
            planned = line.planned_amount
            if planned < 0:
                await line.update(kind="Cost", planned_amount=-planned)
                continue
            if planned == 0 or not line.dimension_value_id or not line.budget:
                continue
            balance = await DimensionValue.balance_between(
                line.dimension_value_id, line.budget.date_from, line.budget.date_to)
            if balance > 0:
                await line.update(kind="Income")
