# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in


class Contract(Model):
    """An employment contract. The Running contract is the single source for the
    employee's schedule, position and department; salary_structure + wage are the
    payroll-ready inputs. One Running contract per employee (running a new one
    supersedes the previous)."""

    _verbose_name = "Contract"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "contract_ref")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope and period are stated rather than assumed.
    _numbering = {
        "contract_ref": {
            "when": "create",
            "sequence": "hr_contract_sequence",
            "date": "date_start",
        },
    }
    _track = True
    _order_by = ["date_start DESC", "id DESC"]
    _collaborate = True
    _follow_fields = ["employee.work_contact"]
    # An ended contract is the record of the terms the employee worked under — past payslips
    # were computed from it. A RUNNING contract is deliberately NOT frozen: it is amended in
    # place while it runs (a raise, an end date, the signed copy, the registered social
    # insurance wage), and other modules add terms of their own to it.
    _controlled_edits = [
        {
            "rows": True,
            "id": "contract_expired",
            "condition": "Q(state='Expired')",
            "exclusions": ["state"],
            "message": "This contract has expired and is kept as the record of past terms. "
                       "Create a new contract for new terms.",
        },
        {
            "rows": True,
            "id": "contract_cancelled",
            "condition": "Q(state='Cancelled')",
            "exclusions": ["state"],
            "message": "This contract is cancelled. Reset it to draft to change it.",
        },
    ]

    name = Char(max_length=255, description="Title")
    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The number is assigned in create(), so the
    # "Draft" placeholder is never what lands in the column.
    contract_ref = Char(max_length=64, readonly=True, index=True, description="Reference")
    employee = ManyToOne(
        "Employee",
        related_name="contracts",
        required=True,
        on_delete="CASCADE",
        description="Employee",
        searchable=True,
    )
    job_position = ManyToOne("JobPosition", related_name="contracts", on_delete="SET NULL", description="Job Position")
    department = ManyToOne("Department", related_name="contracts", on_delete="SET NULL", description="Department")
    date_start = Date(required=True, default=lambda self: company_today(), description="Start Date")
    date_end = Date(description="End Date")
    wage = Monetary(default=0.0, currency_field="currency", description="Wage")
    wage_type = Selection(
        choices=["Monthly", "Hourly", "Annual"],
        default="Monthly",
        description="Wage Type",
    )
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="contracts",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
        # The contract's company's currency — it took the creating user's, so a contract
        # for another company's employee was written in the wrong money.
        calculate="compute_currency",
        store=True,
        readonly=False,
    )

    @Model.calculate("company")
    async def compute_currency(self):
        await self.fetch_related("company", "company__currency")
        for record in self:
            if record.company is not None and record.company.currency is not None:
                record.currency = record.company.currency
    work_schedule = ManyToOne("WorkSchedule", related_name="contracts", on_delete="SET NULL", description="Working Schedule")
    salary_structure = ManyToOne("SalaryStructure", related_name="contracts", on_delete="SET NULL", description="Salary Structure")
    salary_lines = OneToMany("ContractSalaryLine", related_name="contract", description="Salary Details", clone=True)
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
        # Follows the employee: an HR record belongs to the employee's company, not to
        # whoever happened to create it.
        calculate="compute_company",
        store=True,
        readonly=False,
        description="Company",
        required=True,
    )

    @Model.calculate("employee")
    async def compute_company(self):
        """The employee's company — see `Employee.assign_document_company`."""
        await get_model("Employee").assign_document_company(self)

    # Numbering is declared in `_numbering` and filled by the engine.

    async def create(cls, records):
        """A contract made anywhere — the form, an import, the API, a data file — starts with
        one salary line per component of its structure (see `_sync_salary_lines`)."""
        result = await super().create(records)
        await cls._sync_salary_lines(result)
        return result

    # ---- salary detail grid --------------------------------------------------
    #
    # The salary structure is the shared template; the contract's salary_lines are this
    # employee's breakdown of it. A Fixed component carries an editable per-employee
    # amount (a housing allowance that differs by person); a formula component (percentage
    # / bracket / code) is computed and shown read-only — its per-employee variation comes
    # from the wage, so you set the Wage and the grid reflects the resulting breakdown.
    # Picking a structure seeds the grid; changing the wage refreshes the computed rows.

    @Model.ui_effect("salary_structure")
    async def on_salary_structure_change(self):
        """Rebuild the salary-detail grid from the chosen structure, keeping this employee's
        own figures (see `_salary_line_seeds`)."""
        await self._reseed_salary_lines()

    @Model.ui_effect("wage", "wage_type")
    async def on_wage_change(self):
        """Refresh the computed (formula) rows for the new wage, keeping the edits made to
        Fixed rows."""
        if self.salary_lines:
            await self._reseed_salary_lines()

    async def _reseed_salary_lines(self):
        """The form: rebuild the grid from the rows it is showing now."""
        Line = get_model("ContractSalaryLine")
        seeds = await self._salary_line_seeds(self.salary_lines or [])
        self.salary_lines = [await Line.new(seed, init_mode=False) for seed in seeds]

    async def _salary_line_seeds(self, current_lines):
        """One seed per component of the contract's structure. A Fixed component keeps the
        amount `current_lines` states for a component with the same CODE, so neither a new
        wage nor a new structure loses the employee's basic or housing: moving a contract
        onto a duplicate of its structure — how a company customises a standard one — must
        not reset everyone's pay. Every other row is computed from the wage."""
        if not self.salary_structure:
            return []
        carried = await self._fixed_amounts_by_code(current_lines)
        await self.fetch_related("salary_structure", "salary_structure__components")
        components = sorted(self.salary_structure.components or [], key=lambda c: c.sequence)
        amounts = await self._salary_breakdown(components)
        return [
            self._salary_line_seed(
                comp,
                carried[comp.code]
                if self._is_fixed_component(comp) and comp.code in carried
                else amounts.get(comp.id, 0.0),
            )
            for comp in components
        ]

    async def _fixed_amounts_by_code(self, lines):
        """{component code: amount} of the Fixed rows among `lines`."""
        lines = [line for line in lines if line.component_id]
        if not lines:
            return {}
        components = {
            c.id: c for c in await get_model("SalaryComponent").filter(
                id__in=[line.component_id for line in lines]
            ).all()
        }
        return {
            components[line.component_id].code: line.amount
            for line in lines
            if line.component_id in components and self._is_fixed_component(components[line.component_id])
        }

    async def update(cls, records, **vals):
        """Whatever changed the structure, the wage or the lines — the form, a bulk edit, an
        import, the API — the lines come out matching the structure again."""
        result = await super().update(records, **vals)
        if {"salary_structure", "salary_lines", "wage", "wage_type"} & set(vals):
            await cls._sync_salary_lines(records)
        return result

    async def _sync_salary_lines(cls, contracts):
        """Exactly one salary line per component of each contract's structure — the one
        invariant the grid, the payslip and every import rely on.

        A missing component gets a line (a Fixed one carries the amount of a line with the
        same CODE, so moving a contract onto a duplicate of its structure keeps everyone's
        basic and housing); a line for a component the structure no longer has goes; where
        a component has two lines, the newest is the one someone just sent and wins. Kept
        lines take the component's current order and basis, and a computed line its amount
        for the current wage. A Fixed amount is the employee's own and is never touched —
        0 is how a component that does not apply to this employee is written."""
        Line = get_model("ContractSalaryLine")
        for contract in contracts:
            lines = await Line.filter(contract=contract.id).order_by("id DESC").all()
            # Oldest first, so where two lines share a code the newest amount is carried.
            seeds = await contract._salary_line_seeds(list(reversed(lines)))
            wanted = {seed["component"]: seed for seed in seeds}
            kept, stray = {}, []
            for line in lines:  # newest first
                if line.component_id in wanted and line.component_id not in kept:
                    kept[line.component_id] = line
                else:
                    stray.append(line)
            if stray:
                await Line.delete(stray)
            missing = [
                {**seed, "contract": contract.id}
                for component_id, seed in wanted.items()
                if component_id not in kept
            ]
            if missing:
                await Line.create(missing)
            for component_id, line in kept.items():
                changes = line._salary_line_changes(wanted[component_id])
                if changes:
                    await line.update(**changes)

    async def _salary_breakdown(self, components):
        """The amount to show per component. Base module has no payslip engine, so every
        component is a plain fixed amount; hr_payroll overrides this to compute formula
        components from the wage."""
        factor = await self.template_rate(components)
        return {c.id: c.default_amount * factor for c in components}

    def _carries_template_amount(self, component):
        """Does `component` hold an amount written in the structure's currency? hr_payroll
        adds the rate of a Quantity × Rate component."""
        return bool(component.default_amount)

    async def template_rate(self, components, as_of=None):
        """What one unit of a salary structure's amounts is worth in this contract's
        currency, on `as_of` (today in the contract's company when omitted).

        A structure belongs to no company, so its amounts — a Fixed component's default, a
        Quantity × Rate component's rate — are written in the currency of the company whose
        contracts use it. A contract may pay in another (an employee paid in euros by a
        dollar company), and then a $500 housing allowance is its euro equivalent, not €500.
        1.0 when the two agree, on a database with no exchange rates at all, or when none of
        `components` carries an amount to convert — so a contract paid in another currency
        whose structure states no amounts of its own never needs a rate on file."""
        if not any(self._carries_template_amount(component) for component in components):
            return 1.0
        await self.fetch_related("company", "company__currency")
        company_currency = self.company.currency if self.company else None
        if as_of is None:
            as_of = await company_today(self.company_id)
        return await amount_in(1.0, company_currency, self.currency_id, self.company_id, as_of)

    def _is_fixed_component(self, comp):
        """Whether a component's amount is a per-employee figure (editable) rather than
        computed. Base module has no amount_type, so everything is fixed; hr_payroll
        narrows this to amount_type == 'Fixed'."""
        return True

    def _salary_line_seed(self, comp, amount):
        """Seed values for one component's line. hr_payroll extends it to also snapshot the
        component's basis (amount_type)."""
        return {"component": comp.id, "sequence": comp.sequence, "amount": amount}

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
                # Writing the running contract's schedule/position/department back onto the
                # Employee — the contract manager has no Employee write; trusted side-effect
                # of activating the contract, so elevate.
                with elevate():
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


class ContractSalaryLine(Model):
    """One component's value on a specific contract — the per-employee override of the
    salary structure's template. Seeded from the structure when it's chosen; the payslip
    engine reads the line's value if present and falls back to the structure default
    otherwise. Base carries the fixed `amount`; hr_payroll adds the `rate` override for
    percentage / quantity components."""

    _verbose_name = "Contract Salary Line"
    _name_field = "component"
    _order_by = ["sequence ASC", "id ASC"]

    contract = ManyToOne(
        "Contract",
        related_name="salary_lines",
        required=True,
        on_delete="CASCADE",
        description="Contract",
    )
    component = ManyToOne(
        "SalaryComponent",
        related_name="contract_lines",
        required=True,
        on_delete="CASCADE",
        description="Component",
    )
    component_type = Selection(
        choices=["Base", "Allowance", "Deduction", "Employer Contribution"],
        related_field="component__component_type",
        description="Type",
    )
    sequence = Integer(default=10, description="Sequence")
    # This employee's figure for the component. Seeded from the structure default when
    # the grid is populated; the payslip engine reads it directly (a component with no
    # line at all falls back to the structure default).
    amount = Monetary(
        currency_field="currency",
        description="Amount",
        hint="This employee's fixed amount for the component, seeded from the structure default.",
    )
    currency = ManyToOne(
        "Currency",
        related_name="contract_salary_lines",
        store=False,
        related_field="contract__currency",
        on_delete="SET NULL",
        description="Currency",
    )

    async def create(cls, records):
        """A line names a component of its contract's structure — the payslip reads nothing
        else — and a contract has one line per component, so a line sent for a component the
        contract already has (an import, the API) REPLACES that line rather than adding a
        second one the payslip would have to choose between."""
        result = await super().create(records)
        if not result:
            return result
        contracts = {
            c.id: c for c in await get_model("Contract").filter(
                id__in=list({line.contract_id for line in result})
            ).all()
        }
        components = {
            c.id: c for c in await get_model("SalaryComponent").filter(
                id__in=list({line.component_id for line in result})
            ).all()
        }
        for line in result:
            contract, component = contracts[line.contract_id], components[line.component_id]
            if not contract.salary_structure_id:
                raise ValidationError(t(
                    "{component}: this contract has no salary structure yet. Choose one, and its "
                    "components are added to the contract.",
                    component=component.name,
                ))
            if component.structure_id != contract.salary_structure_id:
                raise ValidationError(t(
                    "{component} is not part of this contract's salary structure. Add it to the "
                    "structure, or move the contract to a structure that has it.",
                    component=component.name,
                ))
        # The newest line per (contract, component) stands; any other goes.
        newest = {}
        for line in result:
            newest[(line.contract_id, line.component_id)] = line.id
        replaced = [
            line for line in await cls.filter(
                contract__in=list(contracts), component__in=list(components)
            ).all()
            if newest.get((line.contract_id, line.component_id), line.id) != line.id
        ]
        if replaced:
            await cls.delete(replaced)
        survivors = {line_id for line_id in newest.values()}
        return RecordList(line for line in result if line.id in survivors)

    def _salary_line_changes(self, seed):
        """What `seed` (the structure's view of this line) changes on it: its place in the
        grid, and the amount of a line whose amount is computed rather than the employee's
        own. hr_payroll adds the basis."""
        changes = {}
        if self.sequence != seed["sequence"]:
            changes["sequence"] = seed["sequence"]
        if not self._is_fixed_line() and self.amount != seed["amount"]:
            changes["amount"] = seed["amount"]
        return changes

    def _is_fixed_line(self):
        """Whether the amount is the employee's own. Every line is, until hr_payroll gives
        components a basis."""
        return True
