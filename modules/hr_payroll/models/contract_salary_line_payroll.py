# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ContractSalaryLinePayroll(Model):
    """Payroll surfaces the component's basis (`amount_type`) on the line so the grid can
    show WHY a component's amount is or isn't editable — only a Fixed component has a
    per-employee amount; a Percentage / Bracket / Code component is computed from the
    structure and the contract wage. Snapshotted onto the line at seed time (not a live
    relation) so it's present the instant the grid is populated, before the first save.

    `rate` is a latent per-employee override the engine still honours if set (e.g. via
    the API); it is deliberately not surfaced in the grid — a percentage rate is uniform
    policy that belongs on the structure, and per-employee pay already varies through the
    contract wage."""

    __inherit__ = "ContractSalaryLine"

    amount_type = Selection(
        choices=["Fixed", "Percentage", "Bracket", "Quantity × Rate", "Code"],
        default="Fixed",
        description="Basis",
    )
    rate = Float(
        nullable=True,
        description="Rate",
        hint="Optional per-employee percentage / per-unit rate override; blank uses the structure rate.",
    )

    def _is_fixed_line(self):
        return self.amount_type == "Fixed"

    def _salary_line_changes(self, seed):
        """A component's basis can change after the line was made (a Fixed allowance turned
        into a percentage of basic); the line follows it, and so does whether its amount is
        the employee's own."""
        changes = super()._salary_line_changes(seed)
        if self.amount_type != seed["amount_type"]:
            changes["amount_type"] = seed["amount_type"]
            if seed["amount_type"] != "Fixed" and self.amount != seed["amount"]:
                changes["amount"] = seed["amount"]
        return changes


class ContractPayroll(Model):
    """Compute the salary-detail grid: Fixed components keep their editable per-employee
    amount; formula components are computed from the wage and shown read-only."""

    __inherit__ = "Contract"

    # Social insurance authorities bill on the wage REGISTERED with them, not on this
    # month's pay: Bahrain's SIO and the UAE's GPSSA on the wage registered each January for
    # the whole year, Saudi GOSI on the wage last reported to it. Blank means the contract's
    # own figures are the registered wage — so it is a fact when set, never a 0.
    social_insurance_wage = Monetary(
        nullable=True,
        currency_field="currency",
        description="Social Insurance Wage",
        hint="The wage registered with the social insurance authority, when it differs from "
        "this contract's pay — e.g. a raise that takes effect for contributions only next "
        "January. Leave blank to contribute on the contract's own figures.",
    )

    def _salary_line_seed(self, comp, amount):
        vals = super()._salary_line_seed(comp, amount)
        vals["amount_type"] = comp.amount_type
        return vals

    def _carries_template_amount(self, component):
        """Only two bases read a structure amount: a Fixed component its default, and a
        Quantity × Rate component its rate (money per unit). A percentage, a bracket or a
        formula is worked out from the contract's own figures."""
        if component.amount_type == "Fixed":
            return bool(component.default_amount)
        if component.amount_type == "Quantity × Rate":
            return bool(component.rate)
        return False

    def _is_fixed_component(self, comp):
        return comp.amount_type == "Fixed"

    async def _salary_breakdown(self, components):
        """A Fixed component shows its own per-employee amount; every other basis is
        computed from the contract wage over a standard month, so the grid reads as the
        resulting breakdown (Base = wage, tax/contributions derived from it). Illustrative:
        the payslip recomputes with the real period, leave and overtime."""
        Payslip = get_model("Payslip")
        return await Payslip.contract_breakdown(self, components)
