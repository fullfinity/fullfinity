# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.safe_eval import extract_names


class SalaryComponentPayroll(Model):
    """Adds the computation to a salary component. The amount is one of:
      - Fixed: a flat value;
      - Percentage: `rate`% of a base component (or wage);
      - Bracket: a TaxBracketTable applied to a base (declarative tax/social bands);
      - Quantity × Rate: an input quantity (e.g. overtime_hours) × `rate` per unit;
      - Code: a sandboxed expression over the payslip inputs and prior component codes.
    Formulas are evaluated by the shared safe_eval sandbox — never raw eval."""

    __inherit__ = "SalaryComponent"

    # A standard component is part of the law its localization keeps current — frozen for
    # the same reason as its structure (see SalaryStructurePayroll).
    _controlled_edits = [{
        "rows": False,
        "id": "standard_component",
        "condition": "Q(is_system=True)",
        "exclusions": [],
        "message": "This is a standard component, kept up to date with the law by its payroll "
        "localization. Duplicate its structure to make one of your own.",
    }]
    _system_protected_message = (
        "This is a standard component, kept up to date with the law by its payroll "
        "localization, so it can't be deleted. Duplicate its structure to make one of your own."
    )

    is_system = Boolean(default=False, clone=False, description="Standard Component")
    amount_type = Selection(
        choices=["Fixed", "Percentage", "Bracket", "Quantity × Rate", "Code"],
        default="Fixed",
        description="Amount Type",
    )
    rate = Float(
        default=0.0,
        description="Rate",
        hint="Percentage: % of the base. Quantity × Rate: amount per unit.",
    )
    base_code = Char(
        max_length=64,
        description="Base",
        hint="Percentage / Bracket: the code to apply to (a component code, or wage).",
    )
    bracket_table = ManyToOne(
        "TaxBracketTable",
        related_name="components",
        on_delete="SET NULL",
        description="Bracket Table",
        hint="Bracket: the table whose bands are applied to the base.",
    )
    quantity_code = Char(
        max_length=64,
        description="Quantity",
        hint="Quantity × Rate: the input multiplied by the rate, e.g. overtime_hours, paid_days.",
    )
    formula = Char(
        max_length=1024,
        description="Formula",
        hint="Code: an expression over wage, working_days, paid_days, worked_hours, hourly_rate, "
        "overtime_hours, overtime_amount, and prior component codes — e.g. wage * paid_days / working_days.",
    )

    # ---- the formula vocabulary is checked when the component is SAVED ----------------
    #
    # A formula is data, so nothing checked the names in it until a pay run tried to
    # evaluate it — a misspelt code surfaced as a failed payroll, weeks after it was typed.
    # Every name a component reads (its formula, the base of a percentage or bracket, the
    # quantity of a quantity × rate) must be a built-in payroll input, a component of the
    # same structure, a declared payslip input type or overtime tier, or a tax-table
    # function — the same sources the compute binds (`Payslip.formula_vocabulary`).

    async def create(cls, records):
        result = await super().create(records)
        for component in result:
            await cls._check_vocabulary(component)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if {"formula", "base_code", "quantity_code", "amount_type", "structure"} & set(vals):
            for component in records:
                await cls._check_vocabulary(component)
        return result

    def _contract_line_shape(self):
        return (*super()._contract_line_shape(), self.amount_type, self.rate, self.base_code,
                self.quantity_code, self.formula, self.bracket_table_id)

    async def _check_vocabulary(cls, component):
        names = set()
        if component.formula:
            names |= extract_names(component.formula)
        for code in (component.base_code, component.quantity_code):
            if code:
                names.add(code.strip())
        if not names:
            return
        variables, functions = await get_model("Payslip").formula_vocabulary(component.structure_id)
        unknown = sorted(names - variables - functions)
        if unknown:
            raise ValidationError(t_plural(
                "{name}: {codes} is not a payroll input, a component of this structure, a "
                "payslip input type or a tax table. Check the spelling, or add it under "
                "Payroll Setup, in Payslip Input Types.",
                "{name}: {codes} are not payroll inputs, components of this structure, "
                "payslip input types or tax tables. Check the spelling, or add them under "
                "Payroll Setup, in Payslip Input Types.",
                count=len(unknown),
                name=component.name,
                codes=summarize_list(unknown, limit=3, separator=", "),
            ))
