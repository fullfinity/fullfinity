from fullfinity.engine.base import *


class SalaryComponentPayroll(Model):
    """Adds the computation to a salary component. The amount is one of:
      - Fixed: a flat value;
      - Percentage: `rate`% of a base component (or wage);
      - Bracket: a TaxBracketTable applied to a base (declarative tax/social bands);
      - Quantity × Rate: an input quantity (e.g. overtime_hours) × `rate` per unit;
      - Code: a sandboxed expression over the payslip inputs and prior component codes.
    Formulas are evaluated by the shared safe_eval sandbox — never raw eval."""

    __inherit__ = "SalaryComponent"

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
