from fullfinity.engine.base import *
from datetime import date


class Contract(Model):
    """An employment contract. The Running contract is the single source for the
    employee's schedule, position and department; salary_structure + wage are the
    payroll-ready inputs. One Running contract per employee (running a new one
    supersedes the previous)."""

    _verbose_name = "Contract"
    _track = True
    _order_by = ["date_start DESC", "id DESC"]

    name = Char(max_length=255, description="Title")
    contract_ref = Char(max_length=64, readonly=True, index=True, description="Reference")
    employee = ManyToOne(
        "Employee",
        related_name="contracts",
        required=True,
        on_delete="CASCADE",
        description="Employee",
    )
    job_position = ManyToOne("JobPosition", related_name="contracts", on_delete="SET NULL", description="Job Position")
    department = ManyToOne("Department", related_name="contracts", on_delete="SET NULL", description="Department")
    date_start = Date(required=True, default=lambda self: date.today(), description="Start Date")
    date_end = Date(description="End Date")
    wage = Monetary(default=0.0, currency_field="currency", description="Wage")
    wage_type = Selection(
        choices=["Monthly", "Hourly", "Annual"],
        default="Monthly",
        description="Wage Type",
    )
    currency = ManyToOne("Currency", related_name="contracts", on_delete="RESTRICT", description="Currency")
    work_schedule = ManyToOne("WorkSchedule", related_name="contracts", on_delete="SET NULL", description="Working Schedule")
    salary_structure = ManyToOne("SalaryStructure", related_name="contracts", on_delete="SET NULL", description="Salary Structure")
    state = Selection(
        choices=["Draft", "Running", "Expired", "Cancelled"],
        default="Draft",
        description="Status",
    )
    contract_document = File(description="Signed Contract")
    company = ManyToOne(
        "Company",
        related_name="contracts",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    async def create(cls, records):
        Sequence = get_model("Sequence")
        for record in records:
            if not record.get("contract_ref"):
                d = record.get("date_start") or date.today()
                record["contract_ref"] = await Sequence.get_next("hr_contract_sequence", d)
        return await super().create(records)

    @Model.method
    async def action_run(cls, records):
        Employee = get_model("Employee")
        for contract in records:
            if contract.state not in ("Draft", "Expired"):
                raise UserError("Only a draft or expired contract can be set running.")
            # A new running contract supersedes any other running one for the employee.
            others = await cls.filter(employee=contract.employee_id, state="Running").all()
            for other in others:
                if other.id != contract.id:
                    await cls.update([other], state="Expired")
            await cls.update([contract], state="Running")
            # The running contract is the single source for these employee fields.
            emp_vals = {}
            if contract.work_schedule_id:
                emp_vals["work_schedule"] = contract.work_schedule_id
            if contract.job_position_id:
                emp_vals["job_position"] = contract.job_position_id
            if contract.department_id:
                emp_vals["department"] = contract.department_id
            if emp_vals:
                employee = await Employee.filter(id=contract.employee_id).first()
                await Employee.update([employee], **emp_vals)

    @Model.method
    async def action_expire(cls, records):
        for contract in records:
            if contract.state != "Running":
                raise UserError("Only a running contract can expire.")
            await cls.update([contract], state="Expired")

    @Model.method
    async def action_cancel(cls, records):
        await cls.update(records, state="Cancelled")

    @Model.method
    async def action_reset_to_draft(cls, records):
        await cls.update(records, state="Draft")
