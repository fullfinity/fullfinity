from fullfinity.engine.base import *


class SalaryStructure(Model):
    """A named breakdown of pay into typed components. This is metadata only — the
    inputs a future payslip engine consumes; nothing is computed here."""

    _verbose_name = "Salary Structure"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Structure")
    active = Boolean(default=True, description="Active")
    components = OneToMany("SalaryComponent", related_name="structure", description="Components")


class SalaryComponent(Model):
    """A line of a salary structure (Basic, Housing Allowance, Pension, …). `code` is
    the stable snake_case handle the payslip engine will reference — deliberately not
    a Selection; `component_type` classifies it for the GL/contribution treatment."""

    _verbose_name = "Salary Component"
    _order_by = ["sequence ASC"]

    structure = ManyToOne(
        "SalaryStructure",
        related_name="components",
        required=True,
        on_delete="CASCADE",
        description="Structure",
    )
    name = Char(max_length=255, required=True, description="Component")
    code = Char(max_length=64, required=True, description="Code", hint="Stable handle for the payslip engine, e.g. basic, housing.")
    component_type = Selection(
        choices=["Base", "Allowance", "Deduction", "Employer Contribution"],
        default="Allowance",
        description="Type",
    )
    default_amount = Float(default=0.0, description="Default Amount", hint="Template value; the engine resolves the actual amount per contract.")
    sequence = Integer(default=10, description="Sequence")
