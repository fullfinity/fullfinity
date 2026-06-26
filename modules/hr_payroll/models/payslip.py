from fullfinity.engine.base import *
from fullfinity.engine.safe_eval import safe_eval, FormulaError, _DEFAULT_FUNCTIONS
from collections import namedtuple
from datetime import date, timedelta


# One declared input to the formula namespace. `provider(slip, contract, ctx, memo)`
# is async and may read earlier ctx entries (declarations are evaluated in order);
# `memo` is a per-compute scratch dict for sharing work between providers. The static
# code/label/description double as the formula editor's autocomplete metadata.
InputDef = namedtuple("InputDef", ["code", "label", "description", "provider"])


def _as_date(v):
    return date.fromisoformat(v) if isinstance(v, str) else v


def _make_bracket_fn(mode, rows):
    """rows: [(from, to, rate, formula), ...] sorted. Returns a function of one
    numeric base. Each TaxBracketTable is exposed in formulas as a function named by
    its code, e.g. uk_paye(annual) — the sandbox forbids string literals, so the table
    is the function, not an argument.

    Progressive: each band's rate applies to the portion in the band, summed (most
    income-tax / social bands). Piecewise: find the band the base falls in and
    evaluate its formula on the whole base — for continuous-formula taxes like
    Germany's §32a, where a flat-band approximation would be structurally wrong."""
    def fn(base):
        base = float(base or 0.0)
        if mode == "Piecewise":
            for frm, to, rate, formula in rows:
                upper = to if (to and to > 0) else None
                if base > frm and (upper is None or base <= upper):
                    if formula:
                        return float(safe_eval(formula, {"base": base}, _DEFAULT_FUNCTIONS))
                    return base * (rate / 100.0)
            return 0.0
        tax = 0.0
        for frm, to, rate, formula in rows:
            if base <= frm:
                break
            upper = base if (not to or to <= 0) else min(base, to)
            tax += max(0.0, upper - frm) * (rate / 100.0)
        return tax
    return fn


class PayslipRun(Model):
    """A batch of payslips for a period — generate, compute, lock together."""

    _verbose_name = "Payslip Batch"
    _order_by = ["date_from DESC", "id DESC"]

    name = Char(max_length=255, required=True, description="Batch")
    date_from = Date(required=True, default=lambda self: date.today().replace(day=1), description="From")
    date_to = Date(required=True, default=lambda self: date.today(), description="To")
    state = Selection(choices=["Draft", "Computed", "Locked"], default="Draft", description="Status")
    payslips = OneToMany("Payslip", related_name="run", description="Payslips")
    company = ManyToOne(
        "Company",
        related_name="payslip_runs",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.method
    async def action_generate(cls, records):
        """Create a draft payslip for every employee with a running contract."""
        Contract = get_model("Contract")
        Payslip = get_model("Payslip")
        for run in records:
            contracts = await Contract.filter(state="Running", company=run.company_id).all()
            for c in contracts:
                existing = await Payslip.filter(run=run.id, contract=c.id).first()
                if existing:
                    continue
                await Payslip.create(
                    run=run.id, employee=c.employee_id, contract=c.id,
                    date_from=run.date_from, date_to=run.date_to, company=run.company_id,
                )

    @Model.method
    async def action_compute(cls, records):
        Payslip = get_model("Payslip")
        for run in records:
            slips = await Payslip.filter(run=run.id).all()
            for slip in slips:
                await Payslip._compute_one(slip)
            await cls.update([run], state="Computed")

    @Model.method
    async def action_lock(cls, records):
        Payslip = get_model("Payslip")
        for run in records:
            slips = await Payslip.filter(run=run.id).all()
            if slips:
                await Payslip.update(slips, state="Locked")
            await cls.update([run], state="Locked")


class Payslip(Model):
    """One employee's pay for a period. Computing resolves the contract's salary
    structure into PayslipLines and totals gross / deductions / net."""

    _verbose_name = "Payslip"
    _track = True
    _order_by = ["date_from DESC", "id DESC"]

    employee = ManyToOne("Employee", related_name="payslips", required=True, on_delete="CASCADE", description="Employee")
    contract = ManyToOne("Contract", related_name="payslips", on_delete="SET NULL", description="Contract")
    run = ManyToOne("PayslipRun", related_name="payslips", on_delete="SET NULL", description="Batch")
    date_from = Date(required=True, description="From")
    date_to = Date(required=True, description="To")
    state = Selection(choices=["Draft", "Computed", "Locked"], default="Draft", description="Status")
    lines = OneToMany("PayslipLine", related_name="payslip", description="Lines")
    inputs = OneToMany("PayslipInput", related_name="payslip", description="Other Inputs")
    overtime_claims = OneToMany("Overtime", related_name="payslip", description="Overtime")
    currency = ManyToOne("Currency", related_name="payslips", on_delete="RESTRICT", description="Currency")
    gross = Monetary(default=0.0, currency_field="currency", description="Gross")
    total_deductions = Monetary(default=0.0, currency_field="currency", description="Deductions")
    net = Monetary(default=0.0, currency_field="currency", description="Net Pay")
    employer_cost = Monetary(default=0.0, currency_field="currency", description="Employer Contributions")
    # The computed basis — what the pay was derived from (read-only, set at Compute).
    # Worked/paid days come from the schedule, attendance and approved leave (the single
    # source of truth); to correct them, fix those and recompute — they're not editable.
    working_days = Float(default=0.0, readonly=True, description="Working Days")
    paid_days = Float(default=0.0, readonly=True, description="Paid Days")
    worked_hours = Float(default=0.0, readonly=True, description="Worked Hours")
    overtime_hours = Float(default=0.0, readonly=True, description="Overtime Hours")
    # Settlement: an off-cycle payslip for an event (termination, leave encashment,
    # leave salary advance) rather than the monthly cycle. Regular = the monthly run.
    # A settlement uses its own `salary_structure` (gratuity / encashment formula) and
    # exposes its event inputs (years_of_service, leave_days) to that structure.
    settlement_type = Selection(
        choices=["Regular", "Termination", "Leave Encashment", "Leave Advance"],
        default="Regular",
        description="Type",
    )
    salary_structure = ManyToOne(
        "SalaryStructure", related_name="settlement_payslips", on_delete="SET NULL",
        description="Structure", hint="Overrides the contract's structure (settlements use a gratuity / encashment structure).",
    )
    leave_type = ManyToOne(
        "LeaveType", related_name="settlement_payslips", on_delete="RESTRICT",
        description="Leave Type", hint="Encashment / advance: which leave is being settled.",
    )
    leave_request = ManyToOne(
        "LeaveRequest", related_name="advance_payslips", on_delete="SET NULL",
        description="Leave", hint="Leave Advance: the approved leave being paid in advance.",
    )
    leave_days = Float(default=0.0, description="Leave Days", hint="Encashment / advance: days being settled (exposed to formulas as leave_days).")
    company = ManyToOne(
        "Company",
        related_name="payslips",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.ui_effect("employee")
    async def on_employee_change(self):
        """Onchange convenience: when the employee is set on the form, auto-fill their
        running contract and its currency — so the user doesn't pick the contract by
        hand. Compute still derives the worked-days/overtime basis from source."""
        if not self.employee:
            return
        await self.fetch_related("employee")
        Contract = get_model("Contract")
        contract = await Contract.filter(employee=self.employee.id, state="Running").order_by("date_start DESC").first()
        if not contract:
            return
        self.contract = contract
        await contract.fetch_related("currency")
        if contract.currency:
            self.currency = contract.currency

    # ---- input helpers ------------------------------------------------------

    async def _working_days(self, schedule, company_id, d_from, d_to):
        if not schedule:
            return 0
        await schedule.fetch_related("lines")
        lines = schedule.lines or []
        holidays = await schedule.get_applicable_holidays(company_id)
        n, d = 0, d_from
        while d <= d_to:
            if schedule.get_available_minutes_on_date(lines, d, holidays=holidays) > 0:
                n += 1
            d += timedelta(days=1)
        return n

    async def _expected_hours(self, schedule, company_id, d_from, d_to):
        """Scheduled hours across the period — the divisor for the hourly rate."""
        if not schedule:
            return 0.0
        await schedule.fetch_related("lines")
        lines = schedule.lines or []
        holidays = await schedule.get_applicable_holidays(company_id)
        minutes, d = 0.0, d_from
        while d <= d_to:
            minutes += schedule.get_available_minutes_on_date(lines, d, holidays=holidays)
            d += timedelta(days=1)
        return minutes / 60.0

    async def _unpaid_leave_days(self, emp_id, d_from, d_to):
        LeaveRequest = get_model("LeaveRequest")
        reqs = await LeaveRequest.filter(employee=emp_id, state="Approved").prefetch_related("leave_type").all()
        total = 0.0
        for r in reqs:
            rf = _as_date(r.date_from)
            if r.leave_type and not r.leave_type.is_paid and rf and d_from <= rf <= d_to:
                total += r.duration or 0.0
        return total

    async def _worked_hours(self, emp_id, d_from, d_to):
        Attendance = get_model("Attendance")
        atts = await Attendance.filter(employee=emp_id).all()
        total = 0.0
        for a in atts:
            ci = a.check_in
            ci_date = ci.date() if hasattr(ci, "date") else _as_date(str(ci)[:10])
            if ci_date and d_from <= ci_date <= d_to:
                total += a.worked_hours or 0.0
        return total

    async def _overtime(self, emp_id, d_from, d_to, hourly_rate, payslip_id=None):
        """Approved overtime in the period → (total_hours, total_pay, per_tier_hours).
        Each claim is valued at its category multiplier × the hourly rate — the
        company's own overtime scale, not a statutory constant — so mixed tiers
        (normal 1.25×, weekend 1.5×, …) are summed correctly. Claims already paid by a
        different payslip are excluded (no double-pay). per_tier_hours maps each
        category code to its hours, exposed to formulas as ot_<code>."""
        Overtime = get_model("Overtime")
        claims = await Overtime.filter(employee=emp_id, state="Approved").prefetch_related("category").all()
        hours = amount = 0.0
        per_tier = {}
        for o in claims:
            od = _as_date(o.date)
            if not (od and d_from <= od <= d_to):
                continue
            if o.payslip_id not in (None, payslip_id):
                continue  # already paid by another payslip
            mult = o.category.multiplier if o.category else 1.0
            h = o.hours or 0.0
            hours += h
            amount += h * mult * hourly_rate
            if o.category and o.category.code:
                per_tier[o.category.code] = per_tier.get(o.category.code, 0.0) + h
        return hours, amount, per_tier

    def _hourly_rate(cls, contract, scheduled_hours):
        """Hourly rate used to value overtime. An Hourly wage is the rate directly;
        Monthly/Annual wages are spread over the period's scheduled hours."""
        wage = contract.wage or 0.0
        if contract.wage_type == "Hourly":
            return wage
        period_wage = wage / 12.0 if contract.wage_type == "Annual" else wage
        if scheduled_hours <= 0:
            return 0.0
        return period_wage / scheduled_hours

    def _daily_rate(cls, contract):
        """A calendar-day rate (monthly wage / 30) — the common basis for leave salary
        and gratuity. Country packs that use a different divisor (e.g. /26 working days,
        or basic/30) express that in the settlement formula directly."""
        wage = contract.wage or 0.0
        if contract.wage_type == "Hourly":
            return 0.0  # no monthly figure; use hourly_rate
        monthly = wage / 12.0 if contract.wage_type == "Annual" else wage
        return monthly / 30.0

    async def _years_of_service(self, contract, as_of):
        """Tenure in years from the employee's hire date (the running contract's start
        is the fallback) to `as_of` — the basis for a termination/gratuity formula."""
        await self.fetch_related("employee")
        start = None
        if self.employee and self.employee.hire_date:
            start = _as_date(self.employee.hire_date)
        if not start:
            start = _as_date(contract.date_start)
        if not start or not as_of:
            return 0.0
        return max(0.0, (as_of - start).days / 365.25)

    async def _advance_settled_days(self, contract, company_id, d_from, d_to):
        """Working days in the period already paid by a locked Leave Advance settlement
        (its linked leave overlapping this period) — so the monthly run doesn't pay them
        a second time. Reuses the schedule day-count, like _working_days."""
        Payslip = get_model("Payslip")
        schedule = contract.work_schedule
        if not schedule:
            return 0.0
        advances = await Payslip.filter(
            employee=self.employee_id, settlement_type="Leave Advance", state="Locked",
        ).prefetch_related("leave_request").all()
        if not advances:
            return 0.0
        await schedule.fetch_related("lines")
        lines = schedule.lines or []
        holidays = await schedule.get_applicable_holidays(company_id)
        total = 0.0
        for adv in advances:
            lr = adv.leave_request
            if not lr:
                continue
            lf, lt = _as_date(lr.date_from), _as_date(lr.date_to)
            if not (lf and lt):
                continue
            d = max(lf, d_from)
            end = min(lt, d_to)
            while d <= end:
                if schedule.get_available_minutes_on_date(lines, d, holidays=holidays) > 0:
                    total += 1
                d += timedelta(days=1)
        return float(total)

    # ---- formula namespace (declared once: compute + editor + extension) ----
    #
    # _input_defs declares every variable a salary-component formula can reference.
    # It is the single source of truth for three things:
    #   1. _build_context resolves it into the ctx the formulas evaluate against,
    #   2. formula_namespace() serves it to the formula editor for autocomplete,
    #   3. a custom module extends it — override _input_defs, call super(), append —
    #      and the new input flows into BOTH the compute and the editor with no fork.

    def _input_defs(cls):
        return [
            InputDef("wage", "Wage", "Contract wage for the period", cls._in_wage),
            InputDef("working_days", "Working Days", "Scheduled working days in the period", cls._in_working_days),
            InputDef("unpaid_leave_days", "Unpaid Leave Days", "Approved unpaid leave days in the period", cls._in_unpaid_leave_days),
            InputDef("advance_settled_days", "Advance-Settled Days", "Leave days in the period already paid by a leave advance", cls._in_advance_settled_days),
            InputDef("paid_days", "Paid Days", "Working days minus unpaid leave and advance-settled days", cls._in_paid_days),
            InputDef("worked_hours", "Worked Hours", "Hours clocked from attendance", cls._in_worked_hours),
            InputDef("scheduled_hours", "Scheduled Hours", "Hours the schedule expects in the period", cls._in_scheduled_hours),
            InputDef("hourly_rate", "Hourly Rate", "Wage spread over scheduled hours (overtime base)", cls._in_hourly_rate),
            InputDef("daily_rate", "Daily Rate", "Monthly wage / 30 — leave-salary / gratuity base", cls._in_daily_rate),
            InputDef("years_of_service", "Years of Service", "Tenure from hire date — termination/gratuity base", cls._in_years_of_service),
            InputDef("is_national", "Is National", "1 if the employee's nationality is the company's country, else 0 — national-vs-expat contributions", cls._in_is_national),
            InputDef("leave_days", "Leave Days", "Days being settled on an encashment / advance", cls._in_leave_days),
            InputDef("overtime_hours", "Overtime Hours", "Approved overtime hours in the period", cls._in_overtime_hours),
            InputDef("overtime_amount", "Overtime Pay", "Approved overtime valued at category multiplier × hourly rate", cls._in_overtime_amount),
        ]

    async def _in_wage(cls, slip, contract, ctx, memo):
        return contract.wage or 0.0

    async def _in_working_days(cls, slip, contract, ctx, memo):
        return float(await slip._working_days(contract.work_schedule, slip.company_id, _as_date(slip.date_from), _as_date(slip.date_to)))

    async def _in_unpaid_leave_days(cls, slip, contract, ctx, memo):
        return float(await slip._unpaid_leave_days(slip.employee_id, _as_date(slip.date_from), _as_date(slip.date_to)))

    async def _in_advance_settled_days(cls, slip, contract, ctx, memo):
        return await slip._advance_settled_days(contract, slip.company_id, _as_date(slip.date_from), _as_date(slip.date_to))

    async def _in_paid_days(cls, slip, contract, ctx, memo):
        return max(0.0, ctx.get("working_days", 0.0) - ctx.get("unpaid_leave_days", 0.0) - ctx.get("advance_settled_days", 0.0))

    async def _in_worked_hours(cls, slip, contract, ctx, memo):
        return float(await slip._worked_hours(slip.employee_id, _as_date(slip.date_from), _as_date(slip.date_to)))

    async def _in_scheduled_hours(cls, slip, contract, ctx, memo):
        return round(await slip._expected_hours(contract.work_schedule, slip.company_id, _as_date(slip.date_from), _as_date(slip.date_to)), 2)

    async def _in_hourly_rate(cls, slip, contract, ctx, memo):
        return round(cls._hourly_rate(contract, ctx.get("scheduled_hours", 0.0)), 4)

    async def _in_daily_rate(cls, slip, contract, ctx, memo):
        return round(cls._daily_rate(contract), 4)

    async def _in_years_of_service(cls, slip, contract, ctx, memo):
        return round(await slip._years_of_service(contract, _as_date(slip.date_to)), 2)

    async def _in_is_national(cls, slip, contract, ctx, memo):
        """1.0 if the employee is a national of the company's country, else 0.0 — so a
        formula can split social-insurance contributions by nationality without a
        comparison operator (the sandbox has none): national share × is_national,
        expat share × (1 - is_national)."""
        await slip.fetch_related("employee", "company")
        emp, company = slip.employee, slip.company
        if not (emp and company):
            return 0.0
        await emp.fetch_related("nationality")
        await company.fetch_related("country")
        if emp.nationality and company.country and emp.nationality.id == company.country.id:
            return 1.0
        return 0.0

    async def _in_leave_days(cls, slip, contract, ctx, memo):
        return float(slip.leave_days or 0.0)

    async def _overtime_cached(cls, slip, ctx, memo):
        if "overtime" not in memo:
            memo["overtime"] = await slip._overtime(
                slip.employee_id, _as_date(slip.date_from), _as_date(slip.date_to),
                ctx.get("hourly_rate", 0.0), payslip_id=slip.id,
            )
        return memo["overtime"]

    async def _in_overtime_hours(cls, slip, contract, ctx, memo):
        hours, _amount, _tiers = await cls._overtime_cached(slip, ctx, memo)
        return round(hours, 2)

    async def _in_overtime_amount(cls, slip, contract, ctx, memo):
        _hours, amount, _tiers = await cls._overtime_cached(slip, ctx, memo)
        return round(amount, 2)

    async def _build_context(cls, slip, contract):
        """Resolve the declared inputs into the formula namespace. Inputs are computed
        in declaration order so later ones (paid_days, overtime_amount) can read earlier
        results from ctx."""
        ctx, memo = {}, {}
        for d in cls._input_defs():
            ctx[d.code] = await d.provider(slip, contract, ctx, memo)
        # Merge this payslip's miscellaneous inputs (one-off bonus, commission, a
        # correction) into the namespace, keyed by their code — so a component can read
        # them like any other variable. Entered per payslip; last-write-wins, so a code
        # matching a declared input deliberately overrides it.
        await slip.fetch_related("inputs")
        for inp in (slip.inputs or []):
            if inp.code:
                ctx[inp.code] = inp.amount or 0.0
        # Per-tier overtime hours, keyed ot_<category_code>, so a formula can pay a
        # single tier (e.g. ot_weekend) separately from the overtime_amount total.
        ot = memo.get("overtime")
        if ot:
            for code, hrs in ot[2].items():
                ctx[f"ot_{code}"] = round(hrs, 2)
        return ctx

    async def _build_functions(cls):
        """Expose every active TaxBracketTable as a formula function named by its code,
        e.g. uk_paye(base). Built fresh per compute so rate-table edits take effect."""
        BracketTable = get_model("TaxBracketTable")
        tables = await BracketTable.filter(active=True).prefetch_related("brackets").all()
        funcs = dict(_DEFAULT_FUNCTIONS)
        for t in tables:
            rows = sorted(
                [(b.from_amount or 0.0, b.to_amount or 0.0, b.rate or 0.0, b.formula or "") for b in (t.brackets or [])],
                key=lambda x: x[0],
            )
            funcs[t.code] = _make_bracket_fn(t.mode, rows)
        return funcs

    @Model.method
    async def formula_namespace(cls, records):
        """The variables and functions a salary-component formula may use — served to
        the formula editor for autocomplete and a variable reference. Bracket tables
        appear as callable functions; everything in _input_defs as a variable."""
        variables = [{"code": d.code, "label": d.label, "description": d.description} for d in cls._input_defs()]
        # Per-tier overtime variables (ot_<code>) — one per active overtime category.
        OvertimeCategory = get_model("OvertimeCategory")
        for c in await OvertimeCategory.filter(active=True).all():
            if c.code:
                variables.append({
                    "code": f"ot_{c.code}", "label": f"Overtime: {c.name}",
                    "description": f"Approved hours in the {c.name} tier (×{c.multiplier})",
                })
        funcs = await cls._build_functions()
        builtins = set(_DEFAULT_FUNCTIONS)
        functions = [
            {"code": f"{name}(base)", "label": name, "description": "Bracket table — applies its bands to a base amount"}
            for name in funcs if name not in builtins
        ]
        return {"variables": variables, "functions": functions}

    # ---- compute ------------------------------------------------------------

    async def _compute_one(cls, slip):
        PayslipLine = get_model("PayslipLine")
        await slip.fetch_related("contract", "employee", "salary_structure")
        contract = slip.contract
        if not contract:
            raise UserError("This payslip has no contract to compute from.")
        await contract.fetch_related("salary_structure", "work_schedule")
        # A settlement overrides the contract's monthly structure with its own
        # (gratuity / encashment / leave-advance) structure.
        structure = slip.salary_structure or contract.salary_structure
        if not structure:
            raise UserError("This payslip has no salary structure to compute from.")
        await structure.fetch_related("components")
        components = sorted(structure.components or [], key=lambda c: c.sequence or 0)

        ctx = await cls._build_context(slip, contract)
        funcs = await cls._build_functions()

        # Replace existing lines (recompute is idempotent).
        old = await PayslipLine.filter(payslip=slip.id).all()
        if old:
            await PayslipLine.delete(old)

        gross = deductions = employer = 0.0
        for comp in components:
            amount = round(await cls._component_amount(comp, ctx, funcs), 2)
            ctx[comp.code] = amount
            await PayslipLine.create(
                payslip=slip.id, code=comp.code, name=comp.name,
                component_type=comp.component_type, amount=amount,
            )
            if comp.component_type in ("Base", "Allowance"):
                gross += amount
            elif comp.component_type == "Deduction":
                deductions += amount
            elif comp.component_type == "Employer Contribution":
                employer += amount

        net = round(gross - deductions, 2)
        if net < 0:
            raise UserError(
                f"Payslip net pay is negative ({net}): deductions ({round(deductions, 2)}) "
                f"exceed gross ({round(gross, 2)}). Check the salary structure."
            )
        await cls.update(
            [slip], state="Computed",
            gross=round(gross, 2), total_deductions=round(deductions, 2),
            net=net, employer_cost=round(employer, 2),
            working_days=ctx.get("working_days", 0.0), paid_days=ctx.get("paid_days", 0.0),
            worked_hours=ctx.get("worked_hours", 0.0), overtime_hours=ctx.get("overtime_hours", 0.0),
        )
        await cls._link_overtime(slip)

    async def _link_overtime(cls, slip):
        """Link the period's approved overtime to this payslip — the per-tier basis
        shown on the form, and the guard that stops a second payslip re-paying a claim.
        Idempotent: re-linking the same claims on recompute is a no-op."""
        Overtime = get_model("Overtime")
        d_from, d_to = _as_date(slip.date_from), _as_date(slip.date_to)
        approved = await Overtime.filter(employee=slip.employee_id, state="Approved").all()
        to_link = [
            o for o in approved
            if (od := _as_date(o.date)) and d_from <= od <= d_to and o.payslip_id in (None, slip.id)
        ]
        if to_link:
            await Overtime.update(to_link, payslip=slip.id)

    async def _component_amount(cls, comp, ctx, funcs):
        if comp.amount_type == "Percentage":
            base = ctx.get(comp.base_code, ctx.get("wage", 0.0)) if comp.base_code else ctx.get("wage", 0.0)
            return (comp.rate or 0.0) / 100.0 * (base or 0.0)
        if comp.amount_type == "Bracket":
            await comp.fetch_related("bracket_table")
            if not comp.bracket_table:
                return 0.0
            fn = funcs.get(comp.bracket_table.code)
            if not fn:
                raise UserError(f"Salary component '{comp.name}' references a bracket table that is missing or inactive.")
            base = ctx.get(comp.base_code, ctx.get("wage", 0.0)) if comp.base_code else ctx.get("wage", 0.0)
            return fn(base or 0.0)
        if comp.amount_type == "Quantity × Rate":
            qty = ctx.get(comp.quantity_code, 0.0) if comp.quantity_code else 0.0
            return (qty or 0.0) * (comp.rate or 0.0)
        if comp.amount_type == "Code":
            if not comp.formula:
                return 0.0
            try:
                return float(safe_eval(comp.formula, dict(ctx), funcs))
            except FormulaError as e:
                raise UserError(f"Salary component '{comp.name}' has an invalid formula: {e}")
        return comp.default_amount or 0.0  # Fixed

    @Model.method
    async def action_compute(cls, records):
        for slip in records:
            await cls._compute_one(slip)

    @Model.method
    async def action_lock(cls, records):
        for slip in records:
            await cls._reconcile_on_lock(slip)
        await cls.update(records, state="Locked")

    async def _reconcile_on_lock(cls, slip):
        """Locking a settlement posts its balance reconciliation. A Leave Encashment
        consumes the encashed days from the leave balance (a negative LeaveLedger
        entry); idempotent via the payslip link so a re-lock never double-consumes.
        (Leave Advance reconciles on the *monthly* side — see _advance_settled_days —
        so it needs nothing here; Termination has no balance to consume.)"""
        if slip.settlement_type != "Leave Encashment":
            return
        await slip.fetch_related("leave_type")
        if not slip.leave_type or not slip.leave_days:
            return
        LeaveLedger = get_model("LeaveLedger")
        existing = await LeaveLedger.filter(payslip=slip.id).first()
        if existing:
            return
        await LeaveLedger.create(
            employee=slip.employee_id, leave_type=slip.leave_type.id,
            date=slip.date_to, quantity=-abs(slip.leave_days),
            source="Adjustment", payslip=slip.id, company=slip.company_id,
        )


class PayslipLine(Model):
    """One computed component on a payslip."""

    _verbose_name = "Payslip Line"
    _order_by = ["id ASC"]

    payslip = ManyToOne("Payslip", related_name="lines", required=True, on_delete="CASCADE", description="Payslip")
    code = Char(max_length=64, description="Code")
    name = Char(max_length=255, description="Component")
    component_type = Selection(
        choices=["Base", "Allowance", "Deduction", "Employer Contribution"],
        default="Allowance",
        description="Type",
    )
    amount = Monetary(default=0.0, description="Amount")


class PayslipInput(Model):
    """A miscellaneous per-payslip input — an ad-hoc amount keyed by `code` that a
    salary-component formula can reference (a one-off bonus, commission, a correction).
    Unlike a structure component (the recurring template), an input is entered on a
    single payslip and merged into the formula namespace, so a component can read it —
    e.g. `Code: bonus`, or `Quantity × Rate` over a keyed-in quantity."""

    _verbose_name = "Payslip Input"
    _order_by = ["sequence ASC", "id ASC"]

    payslip = ManyToOne("Payslip", related_name="inputs", required=True, on_delete="CASCADE", description="Payslip")
    name = Char(max_length=255, description="Description")
    code = Char(max_length=64, required=True, description="Code", hint="The handle a component formula references, e.g. bonus, commission.")
    amount = Float(default=0.0, description="Amount")
    sequence = Integer(default=10, description="Sequence")
