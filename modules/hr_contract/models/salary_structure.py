# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SalaryStructure(Model):
    """A named breakdown of pay into typed components. This is metadata only — the
    inputs a future payslip engine consumes; nothing is computed here."""

    _verbose_name = "Salary Structure"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Structure")
    active = Boolean(default=True, description="Active")
    components = OneToMany("SalaryComponent", related_name="structure", description="Components", clone=True)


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
    default_amount = Monetary(
        default=0.0,
        description="Default Amount",
        currency_field="currency",
        hint="Template value, in the payroll currency; the engine resolves the actual amount per contract. A contract paid in another currency shows its equivalent.",
    )
    # The currency the template amount is written in: a structure belongs to no company, so it
    # is read in the payroll currency of the company reading it (`Contract.payroll_currency`)
    # — the money its country's law, and so its structure, is written in.
    currency = ManyToOne(
        "Currency",
        related_name="salary_components_currency",
        description="Currency",
        calculate="compute_currency",
        store=False,
        on_delete="SET NULL",
    )
    sequence = Integer(default=10, description="Sequence")

    @Model.calculate()
    async def compute_currency(self):
        currency_id = await get_model("Configuration").get_config("payroll_currency")
        currency = await get_model("Currency").filter(id=currency_id).first() if currency_id else None
        for record in self:
            record.currency = currency

    # ---- every contract on the structure follows it ------------------------------------
    #
    # A contract holds one salary line per component of its structure
    # (`Contract._sync_salary_lines`). So a component added to a structure appears on every
    # contract using it, one moved to another structure moves with it, and a change to how
    # one is computed reaches the amounts those contracts show.

    async def create(cls, records):
        result = await super().create(records)
        await cls._sync_contracts({component.structure_id for component in result})
        return result

    async def update(cls, records, **vals):
        before = {record.id: record._contract_line_shape() for record in records}
        result = await super().update(records, **vals)
        changed = [record for record in records if record._contract_line_shape() != before[record.id]]
        if changed:
            structures = {record.structure_id for record in changed}
            structures |= {before[record.id][0] for record in changed}
            await cls._sync_contracts(structures)
        return result

    async def delete(cls, records):
        structures = {record.structure_id for record in records}
        result = await super().delete(records)
        # The lines went with the component; what is left may be computed from it.
        await cls._sync_contracts(structures)
        return result

    def _contract_line_shape(self):
        """What a contract's line for this component is made from — the structure it belongs
        to first. hr_payroll adds how it is computed."""
        return (self.structure_id, self.sequence, self.default_amount)

    async def _sync_contracts(cls, structure_ids):
        structure_ids = [structure_id for structure_id in structure_ids if structure_id]
        if not structure_ids:
            return
        Contract = get_model("Contract")
        contracts = await Contract.filter(salary_structure__in=structure_ids).all()
        if contracts:
            await Contract._sync_salary_lines(contracts)
