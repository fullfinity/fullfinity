# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.safe_eval import safe_eval, FormulaError, _DEFAULT_FUNCTIONS
from fullfinity.engine.utils import is_zero, money_is_zero, round_money
from collections import namedtuple
from datetime import date, timedelta


# One declared input to the formula namespace. `provider(slip, contract, ctx, memo)`
# is async and may read earlier ctx entries (declarations are evaluated in order);
# `memo` is a per-compute scratch dict for sharing work between providers. The static
# code/label/description double as the formula editor's autocomplete metadata.
InputDef = namedtuple("InputDef", ["code", "label", "description", "provider"])

# The declared inputs a payslip keeps as its computed basis (see `Payslip.compute_basis`).
# `unpaid_time_off_days` is not shown but `paid_days` is derived from it.
_BASIS_INPUTS = frozenset({"working_days", "unpaid_time_off_days", "paid_days", "worked_hours", "overtime_hours"})
# What decides which overtime and inputs fall to a payslip (see `_gather_period_inputs`).
_PERIOD_KEYS = frozenset({"employee", "contract", "date_from", "date_to", "settlement_type"})
_BASIS_FIELDS = ("working_days", "paid_days", "worked_hours", "overtime_hours")


async def _company_month_start():
    """The first of the acting company's month — a payroll batch's default start."""
    return (await company_today()).replace(day=1)


def _as_date(v):
    return date.fromisoformat(v) if isinstance(v, str) else v


def _date_number(value):
    """A date as the number YYYYMMDD (0 for none) — formulas have no dates, and a number
    orders the same way, so a rate table can be keyed on it."""
    value = _as_date(value) if value else None
    return float(value.year * 10000 + value.month * 100 + value.day) if value else 0.0


async def _scheduled_minutes(schedule, company_id, d_from, d_to):
    """[(day, scheduled minutes)] for every day in [d_from, d_to] the schedule works —
    company holidays excluded. Without a schedule every calendar day counts, at 0 minutes:
    a day count is still answerable, an hour count is not."""
    if not schedule:
        days, d = [], d_from
        while d <= d_to:
            days.append((d, 0.0))
            d += timedelta(days=1)
        return days
    await schedule.fetch_related("lines")
    lines = schedule.lines or []
    holidays = await schedule.get_applicable_holidays(company_id)
    days, d = [], d_from
    while d <= d_to:
        minutes = schedule.get_available_minutes_on_date(lines, d, holidays=holidays)
        if minutes > 0:
            days.append((d, minutes))
        d += timedelta(days=1)
    return days


def _add_years(day, years):
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February in a year that has none
        return day.replace(year=day.year + years, day=28)


def _add_months(day, months):
    month = day.month - 1 + months
    year, month = day.year + month // 12, month % 12 + 1
    return day.replace(year=year, month=month, day=min(day.day, _month_end(day.replace(year=year, month=month, day=1)).day))


def _request_day_weight(request, minutes):
    """How much of one working day a request takes: half a day for a single half-day
    request, an hourly request's share of the day's scheduled hours, else the whole day."""
    if request.time_off_type and request.time_off_type.unit == "Hour":
        if request.date_from == request.date_to and minutes:
            return min(1.0, request.duration * 60.0 / minutes)
        return 1.0
    if request.half_day and request.date_from == request.date_to:
        return 0.5
    return 1.0


async def _tier_fractions(employee_id, start, leave_type, until):
    """{calendar day: share of the day's pay} for every day of `leave_type` the employee
    has taken up to `until` — the type's pay tiers applied in order across its year.

    Days are counted as the laws count them: calendar days of leave, weekends inside it
    included. Leave before `paid_after_months` of service is unpaid and consumes nothing.
    Unused paid days roll into the next year up to `pay_tier_carry_over` (Bahrain's 240)."""
    requests = await get_model("TimeOffRequest").filter(
        Q(employee__id=employee_id) & Q(state="Approved") & Q(time_off_type__id=leave_type.id)
        & Q(date_from__lte=until)
    ).order_by("date_from ASC", "id ASC").all()
    days = {}
    for request in requests:
        day, last = _as_date(request.date_from), min(_as_date(request.date_to), until)
        weight = 0.5 if request.half_day and request.date_from == request.date_to else 1.0
        while day <= last:
            days[day] = max(days.get(day, 0.0), weight)
            day += timedelta(days=1)
    if not days:
        return {}
    qualify = _add_months(start, leave_type.paid_after_months) if start and leave_type.paid_after_months else None
    tiers = sorted(leave_type.pay_tiers or [], key=lambda tier: (tier.sequence, tier.id))
    if not tiers:
        return {day: (0.0 if qualify and day < qualify else 1.0) for day in days}

    mode = leave_type.pay_tier_year
    if mode == "Year of Service" and not start:
        mode = "Calendar Year"
    ordered = sorted(days)

    # The years the tiers run in, in order, each with its days. A year with no leave still
    # counts: its unused days are what a carry-over carries.
    if mode == "Year From First Day of Leave":
        windows, window_end = [], None
        for day in ordered:
            if window_end is None or day >= window_end:
                windows.append([])
                window_end = _add_years(day, 1)
            windows[-1].append(day)
    elif mode == "Calendar Year":
        first = start.year if start else ordered[0].year
        windows = [[d for d in ordered if d.year == year] for year in range(first, until.year + 1)]
    else:  # Year of Service
        def service_year(day):
            n = day.year - start.year
            return n - 1 if day < _add_years(start, n) else n
        windows = [[d for d in ordered if service_year(d) == n] for n in range(0, service_year(until) + 1)]

    carry_cap = leave_type.pay_tier_carry_over if mode != "Year From First Day of Leave" else 0.0
    carried = [0.0] * len(tiers)
    fractions = {}
    for window in windows:
        room = [tier.days + carried[i] for i, tier in enumerate(tiers)]
        for day in window:
            weight = days[day]
            if qualify and day < qualify:
                fractions[day] = 0.0
                continue
            left, paid = weight, 0.0
            for i, tier in enumerate(tiers):
                take = min(left, room[i])
                room[i] -= take
                paid += take * tier.pay_percent / 100.0
                left -= take
                if left <= 0:
                    break
            fractions[day] = paid / weight
        budget = carry_cap
        carried = [0.0] * len(tiers)
        for i, tier in enumerate(tiers):
            if budget <= 0 or tier.pay_percent <= 0:
                continue
            carried[i] = min(room[i], budget)
            budget -= carried[i]
    return fractions


async def _time_off_unpaid(employee, start, schedule, company_id, d_from, d_to):
    """(unpaid share, wholly unpaid days) of the employee's approved time off on the working
    days of [d_from, d_to] — the one answer to "how much of this period is not paid".

    A day of an unpaid type counts whole; a day of a type paid by tiers counts the part its
    tier does not pay (a half-pay sick day is half a day unpaid); any other paid leave counts
    nothing. Each day falls in the period it is taken in — a request is no longer booked
    entirely into the month it starts. The second figure counts only days paid nothing at
    all, which is what a law excluding "unpaid absence" from service means."""
    requests = await get_model("TimeOffRequest").filter(
        Q(employee__id=employee.id) & Q(state="Approved")
        & Q(date_from__lte=d_to) & Q(date_to__gte=d_from)
    ).prefetch_related("time_off_type", "time_off_type__pay_tiers").all()
    if not requests:
        return 0.0, 0.0
    working = dict(await _scheduled_minutes(schedule, company_id, d_from, d_to))
    tiered = {}
    share = whole = 0.0
    for request in requests:
        leave_type = request.time_off_type
        if not leave_type:
            continue
        uses_tiers = leave_type.is_paid and (leave_type.pay_tiers or leave_type.paid_after_months)
        if uses_tiers and leave_type.id not in tiered:
            tiered[leave_type.id] = await _tier_fractions(employee.id, start, leave_type, d_to)
        day = max(_as_date(request.date_from), d_from)
        last = min(_as_date(request.date_to), d_to)
        while day <= last:
            if day in working:
                weight = _request_day_weight(request, working[day])
                if not leave_type.is_paid:
                    paid = 0.0
                elif uses_tiers:
                    paid = tiered[leave_type.id].get(day, 1.0)
                else:
                    paid = 1.0
                share += weight * (1.0 - paid)
                if paid <= 0:
                    whole += weight
            day += timedelta(days=1)
    return round(share, 4), round(whole, 4)


def _month_end(day):
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def _number_date(value):
    """The inverse of `_date_number`: YYYYMMDD back to a date."""
    n = int(value)
    return date(n // 10000, (n // 100) % 100, n % 100)


def _service_functions(start, as_of):
    """Functions of the employee's own service, for a formula to call.

    `service_years_before(YYYYMMDD)`: years served up to that date (or up to the payslip
    date when that is earlier) — the part of a tenure a law treats differently, such as
    Bahrain's expat leaving indemnity, owed by the employer only for service before
    1 March 2024 and by the Social Insurance Organization after it.
    """
    def service_years_before(cutoff):
        if not start or not as_of:
            return 0.0
        end = min(_number_date(cutoff), as_of)
        return round(max(0.0, (end - start).days / 365.25), 2)

    return {"service_years_before": service_years_before}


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

    # Once computed/locked a batch's period and payslips are settled — only its state
    # (via the Compute/Lock buttons) may still change. Compute recomputes the child
    # payslips (a separate model), so this doesn't block it.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Computed', 'Locked'])",
    }]

    name = Char(max_length=255, required=True, description="Batch")
    date_from = Date(required=True, default=lambda self: _company_month_start(), description="From")
    date_to = Date(required=True, default=lambda self: company_today(), description="To")
    state = Selection(choices=["Draft", "Computed", "Locked"], default="Draft", description="Status")
    # Generated by the run (the form offers no Add); a draft can be taken out of it, which
    # deletes that payslip — Generate brings it back while the employee is still in scope.
    payslips = OneToMany("Payslip", related_name="run", description="Payslips")
    # Who the run is for. Both blank: everyone in the company with a contract in the period.
    # Otherwise the employees of these departments together with the employees named — a
    # department's run that also pays its manager, or an off-cycle run for a few people.
    departments = ManyToMany(
        "Department",
        related_name="payslip_runs",
        through="FkPayslipRunDepartment",
        description="Departments",
        hint="Only employees of these departments. Leave blank for every department.",
    )
    employees = ManyToMany(
        "Employee",
        related_name="payslip_runs",
        through="FkPayslipRunEmployee",
        description="Employees",
        hint="These employees, in addition to any departments chosen. Leave both blank for everyone.",
    )
    company = ManyToOne(
        "Company",
        related_name="payslip_runs",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )
    # Mirrors the company's own currency (non-stored) so the settlement rollups below have
    # something to render against — a batch holds no amounts of its own.
    currency = ManyToOne(
        "Currency",
        related_name="payslip_runs",
        on_delete="SET NULL",
        description="Currency",
        related_field="company__currency",
        store=False,
    )

    # ---- settlement rollups --------------------------------------------------
    # "Is this run actually paid?" — answered by the DATABASE, one grouped query for the
    # whole list, never a query per row. A partly-paid run is the normal case (a late
    # starter, a correction, someone paid by cheque), so the batch reports the split
    # rather than a single yes/no.
    paid_count = Integer(
        aggregate=Count("payslips", filter=Q(payment_status="Paid")),
        store=False,
        description="Paid",
    )
    unpaid_count = Integer(
        aggregate=Count(
            "payslips",
            filter=Q(state="Locked") & Q(payment_status__in=["Unpaid", "Partially Paid"]),
        ),
        store=False,
        description="Awaiting Payment",
    )
    amount_outstanding = Monetary(
        aggregate=Sum("payslips__amount_due", filter=Q(state="Locked")),
        store=False,
        currency_field="currency",
        description="Outstanding",
    )

    async def _period_contracts(cls, run):
        """{employee id: contract} — the contract each employee in the run's scope is paid
        on for its period: the latest-started one that covers part of it.

        Judged by the PERIOD, not by today's status: a payroll run late must still pay
        someone whose contract ended during the period (it is Expired by now), and must not
        pay a period a contract had not started. An Expired contract with no end date says
        nothing about when it ended, so it does not count."""
        await run.fetch_related("departments", "employees")
        flt = (
            Q(company=run.company_id) & Q(date_start__lte=run.date_to)
            & (
                (Q(state="Running") & (Q(date_end__isnull=True) | Q(date_end__gte=run.date_from)))
                | (Q(state="Expired") & Q(date_end__gte=run.date_from))
            )
        )
        department_ids = [d.id for d in (run.departments or [])]
        employee_ids = [e.id for e in (run.employees or [])]
        if department_ids or employee_ids:
            scope = Q(id__in=[])
            if department_ids:
                scope |= Q(employee__department__in=department_ids)
            if employee_ids:
                scope |= Q(employee__in=employee_ids)
            flt &= scope
        contracts = await (
            get_model("Contract").filter(flt).order_by("date_start DESC", "id DESC").all()
        )
        chosen = {}
        for contract in contracts:
            chosen.setdefault(contract.employee_id, contract)
        return chosen

    @Model.method
    async def action_generate(cls, records):
        """Create a draft payslip for every employee in the run's scope whose contract
        covers its period — one per employee; an employee who already has one in the run
        is left as they are."""
        Payslip = get_model("Payslip")
        for run in records:
            chosen = await cls._period_contracts(run)
            have = {s.employee_id for s in await Payslip.filter(run=run.id).all()}
            vals = [
                {
                    "run": run.id, "employee": employee_id, "contract": contract.id,
                    "date_from": run.date_from, "date_to": run.date_to, "company": run.company_id,
                }
                for employee_id, contract in chosen.items() if employee_id not in have
            ]
            if vals:
                await Payslip.create(vals)

    @Model.method
    async def action_compute(cls, records):
        """Compute every payslip in the batch that is still open. A slip already locked (a
        straggler paid early) or cancelled keeps the figures it has — those are behind
        ledger entries and payments, and only cancelling that one slip reopens it."""
        Payslip = get_model("Payslip")
        for run in records:
            slips = await Payslip.filter(run=run.id, state__in=["Draft", "Computed"]).all()
            for slip in slips:
                await Payslip._compute_one(slip)
            await cls.update([run], state="Computed")

    @Model.method
    async def action_lock(cls, records):
        """Lock the batch's open payslips THROUGH the payslip's own lock, so each one does
        everything locking a payslip means — a leave encashment consumes the days it pays
        out. Flipping the state directly here skipped that, and a batch-locked encashment
        paid the leave without ever taking it off the balance."""
        Payslip = get_model("Payslip")
        for run in records:
            slips = await Payslip.filter(run=run.id, state__in=["Draft", "Computed"]).all()
            if slips:
                await Payslip.action_lock(slips)
            await cls.update([run], state="Locked")

    @Model.method
    async def action_reset_to_draft(cls, records):
        """Reopen a computed run: its computed payslips go back to Draft and the run with
        them, so Generate Payslips can add anyone whose contract started since and the
        payslips can take new inputs before they are computed again.

        The same limit as a payslip's own Reset to Draft: nothing locked is reopened. A run
        that is locked is refused, and a payslip already locked inside a computed run (paid
        early, say) stays as it is — only cancelling that payslip reopens it."""
        Payslip = get_model("Payslip")
        for run in records:
            if run.state != "Computed":
                raise UserError(t("Only a computed pay run can be reset to draft."))
        for run in records:
            computed = await Payslip.filter(run=run.id, state="Computed").all()
            if computed:
                await Payslip.action_reset_to_draft(computed)
            await cls.update([run], state="Draft")

    @Model.method
    async def action_mark_paid(cls, records):
        """Settle every locked payslip in the batch that is still outstanding.

        Deliberately additive, not a state flip on the batch: a run pays in more than one
        go (a late starter, a correction, someone taking a cheque), so running this again
        after the stragglers are locked settles only what is still owed and leaves the
        rest alone.
        """
        Payslip = get_model("Payslip")
        slips = []
        for run in records:
            slips.extend(await Payslip.filter(run=run.id, state="Locked").all())
        if not slips:
            raise UserError(t("Lock the payslips before recording payment."))
        return await Payslip.action_mark_paid(slips)


class Payslip(Model):
    """One employee's pay for a period. Computing resolves the contract's salary
    structure into PayslipLines and totals gross / deductions / net."""

    _verbose_name = "Payslip"
    _track = True
    _order_by = ["date_from DESC", "id DESC"]

    # A computed or locked payslip is read-only — its figures are the outcome of Compute
    # and mustn't be hand-edited. Only `state` may still change (via the Compute/Lock
    # buttons). Compute itself sets gross/net/lines etc.; those writes come from the
    # button handler, not a user form edit, so they're not the concern here.
    #
    # The payment fields are exempt because settlement happens WHILE the slip is locked —
    # that is the whole point of locking first. Leaving them out freezes the record before
    # anyone can be paid, and nothing catches it: the suite runs under an ambient
    # `elevate()`, which skips this check entirely, so the failure only appears in the UI.
    # Calculated fields (payment_status, amount_due) are auto-exempt and are not listed.
    #
    # A LOCKED payslip is the record behind its ledger entry and its payment, so it is
    # frozen for good: Compute refuses it too (see `_compute_one`), and the only way to
    # change one is to Cancel it — which reverses what locking did — and reset it to Draft.
    _controlled_edits = [{
        "exclusions": ["state", "amount_paid", "payment_date", "payment_reference"],
        "condition": "Q(state__in=['Computed', 'Locked', 'Cancelled'])",
    }]
    _collaborate = True
    _follow_fields = ["employee.work_contact"]

    employee = ManyToOne("Employee", related_name="payslips", required=True, on_delete="CASCADE", description="Employee", searchable=True)
    # The employee's running contract unless one is named (compute_contract).
    contract = ManyToOne(
        "Contract", related_name="payslips", on_delete="SET NULL", description="Contract",
        calculate="compute_contract", store=True, readonly=False,
    )
    run = ManyToOne("PayslipRun", related_name="payslips", on_delete="SET NULL", description="Batch")
    date_from = Date(required=True, description="From")
    date_to = Date(required=True, description="To")
    state = Selection(
        choices=["Draft", "Computed", "Locked", "Cancelled"], default="Draft", description="Status"
    )
    # Computed from the salary structure; compute rewrites them, so nothing is typed here.
    lines = OneToMany("PayslipLine", related_name="payslip", description="Lines", clone=True, readonly=True)
    inputs = OneToMany("PayslipInput", related_name="payslip", description="Other Inputs", clone=True)
    # Pulled in from approved attendance overtime at compute — shown, not entered.
    overtime_claims = OneToMany("Overtime", related_name="payslip", description="Overtime", readonly=True)
    # THE PAYROLL CURRENCY — the one this payslip is worked out, filed, booked and settled
    # in: the company's Payroll Currency (`Contract.payroll_currency`). Salary structures,
    # bracket tables and numbers in formulas carry no currency and are law written in it; a
    # contract paying in another is converted INTO it at the period's rate, and the net comes
    # back OUT in the contract's currency (`pay_amount`). Set by compute.
    currency = ManyToOne(
        "Currency",
        related_name="payslips",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
        calculate="compute_currency",
        store=True,
        readonly=False,
    )
    gross = Monetary(default=0.0, currency_field="currency", description="Gross")
    total_deductions = Monetary(default=0.0, currency_field="currency", description="Deductions")
    net = Monetary(default=0.0, currency_field="currency", description="Net Pay")
    employer_cost = Monetary(default=0.0, currency_field="currency", description="Employer Contributions")
    # The other edge: the currency the contract states the pay in, and the net in it. The
    # rate is fixed at compute — the period's last day — so the figure the employee is told
    # does not move with every later rate.
    pay_currency = ManyToOne(
        "Currency",
        related_name="payslips_paid_in",
        on_delete="RESTRICT",
        description="Contract Currency",
        calculate="compute_pay_currency",
        store=True,
        readonly=True,
    )
    pay_rate = Float(
        default=1.0,
        readonly=True,
        description="Contract Rate",
        hint="1 unit of the payslip's currency in the contract's currency, on the period's last day.",
        clone=False,
    )
    pay_amount = Monetary(
        calculate="compute_pay_amount",
        store=True,
        currency_field="pay_currency",
        description="Net Pay in Contract Currency",
        hint="The net pay in the currency the contract states the salary in, at the period's rate.",
    )
    # A form rule cannot compare two fields, so "is the contract paid in another currency"
    # is a flag of its own.
    paid_in_other_currency = Boolean(calculate="compute_paid_in_other_currency", store=False, description="Paid in Another Currency")

    # ---- settlement: has the money actually left the bank? -------------------
    # Locking a payslip finalises the FIGURES. It says nothing about whether the person was
    # paid, and without that a partly-paid run is unanswerable: the control account shows a
    # residue and you work the names out by hand. These fields are the payroll-side answer.
    #
    # They live HERE, in the free module, because "who have we not paid yet" is a payroll
    # question and hr_payroll ships without any accounting module. The accounting bridge
    # extends `register_payment` to book the bank movement and clear the payable; it does
    # not become the source of truth for the state. (And note this is NOT the same axis as
    # `settlement_type` below, which is about why an off-cycle slip exists.)
    amount_paid = Monetary(
        default=0.0,
        currency_field="currency",
        description="Amount Paid",
        hint="How much of the net pay has actually been transferred.",
        clone=False,
    )
    amount_due = Monetary(
        calculate="compute_payment_status",
        store=True,
        currency_field="currency",
        description="Outstanding",
        clone=False,
    )
    payment_status = Selection(
        choices=["Unpaid", "Partially Paid", "Paid"],
        default="Unpaid",
        description="Payment Status",
        calculate="compute_payment_status",
        store=True,
        track=True,
        clone=False,
    )
    payment_date = Date(description="Paid On", clone=False)
    payment_reference = Char(
        max_length=128,
        description="Payment Reference",
        hint="The transfer, salary file or cheque the payment was made by.",
        clone=False,
        searchable=True,
    )
    # The computed basis — what the pay is derived from. It follows the employee, contract
    # and period as they are edited, through the same input providers Compute reads, so a
    # draft shows the figures Compute will use; Compute refreshes it, because attendance,
    # time off and overtime can move after the payslip is made. Worked/paid days come from
    # the schedule, attendance and approved leave (the single source of truth); to correct
    # them, fix those and recompute — they're not editable.
    working_days = Float(calculate="compute_basis", store=True, description="Working Days")
    paid_days = Float(calculate="compute_basis", store=True, description="Paid Days")
    worked_hours = Float(calculate="compute_basis", store=True, description="Worked Hours")
    overtime_hours = Float(calculate="compute_basis", store=True, description="Overtime Hours")
    # Settlement: an off-cycle payslip for an event (termination, leave encashment,
    # leave salary advance) rather than the monthly cycle. Regular = the monthly run.
    # A settlement uses its own `salary_structure` (gratuity / encashment formula) and
    # exposes its event inputs (years_of_service, time_off_days) to that structure.
    settlement_type = Selection(
        choices=["Regular", "Termination", "Leave Encashment", "Leave Advance"],
        default="Regular",
        description="Type",
    )
    salary_structure = ManyToOne(
        "SalaryStructure", related_name="settlement_payslips", on_delete="SET NULL",
        description="Structure", hint="Overrides the contract's structure (settlements use a gratuity / encashment structure).",
    )
    time_off_type = ManyToOne(
        "TimeOffType", related_name="settlement_payslips", on_delete="RESTRICT",
        description="Time Off Type", hint="Encashment / advance: which kind of time off is being settled.",
    )
    time_off_request = ManyToOne(
        "TimeOffRequest", related_name="advance_payslips", on_delete="SET NULL",
        description="Time Off", hint="Leave Advance: the approved time off being paid in advance.",
    )
    time_off_days = Float(default=0.0, description="Time Off Days", hint="Encashment / advance: days being settled (exposed to formulas as time_off_days).")
    # Leave Advance: when the money has to reach the employee — the last working day before
    # the leave starts. Derived from the time off, like the advance's period and days.
    payment_due = Date(
        description="Pay By",
        hint="Leave Advance: the last working day before the leave starts.",
        readonly=True,
    )
    departure_reason = Selection(
        choices=["Termination by Employer", "Resignation", "End of Contract"],
        description="Departure Reason",
        hint="Termination: why employment ended. Some laws reduce the end-of-service award on "
        "resignation (exposed to formulas as is_resignation).",
    )
    company = ManyToOne(
        "Company",
        related_name="payslips",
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

    # `currency` is declared because the rounding below is read off it: a stored compute
    # only re-runs for the dependencies it names, so leaving it out would let a slip keep
    # a status derived from the wrong currency's rounding.
    @Model.calculate("net", "amount_paid", "state", "currency")
    async def compute_payment_status(self):
        """What is still owed on this payslip, and the marker that says so.

        Only a LOCKED slip is payable, so anything earlier reads Unpaid with its whole net
        outstanding regardless of what `amount_paid` happens to hold — a draft that is
        recomputed to a different net must not inherit a settled-looking status.
        """
        for record in self:
            rounding = record.currency.rounding if record.currency else 0.01
            net = record.net
            paid = record.amount_paid if record.state == "Locked" else 0.0
            due = round_money(net - paid, record.currency)
            record.amount_due = due
            if paid <= 0:
                record.payment_status = "Unpaid"
            elif due <= 0 or is_zero(due, rounding=rounding):
                record.payment_status = "Paid"
            else:
                record.payment_status = "Partially Paid"

    async def get_display_name(self):
        # No stored name field — render "Employee - Period" (with the settlement
        # type for off-cycle slips) so relations/breadcrumbs don't show a bare id.
        for record in self:
            await record.fetch_related("employee")
            emp = record.employee.name if record.employee else ""
            d_from, d_to = record.date_from, record.date_to
            if d_from and d_to:
                if (d_from.year, d_from.month) == (d_to.year, d_to.month):
                    period = format_localized(d_from, "%b %Y")
                else:
                    period = f"{format_localized(d_from, '%d %b')} – {format_localized(d_to, '%d %b %Y')}"
            elif d_from:
                period = format_localized(d_from, "%b %Y")
            else:
                period = ""
            parts = [emp]
            if record.settlement_type and record.settlement_type != "Regular":
                parts.append(record.settlement_type)
            if period:
                parts.append(period)
            label = " - ".join(part for part in parts if part)
            record.display_name = label or str(record.id)

    @Model.calculate("employee")
    async def compute_contract(self):
        """The employee's running contract — the latest started — so nobody picks it by
        hand, on a slip made through the API or an import as much as on the form. A
        contract named with the slip stands (a settlement names a terminated one). The
        contract belongs to the employee, so a slip whose employee changes never keeps the
        previous one's: left pointing at someone else's contract it would compute from
        their salary."""
        slips = list(self)
        if not slips:
            return
        employee_ids = sorted({slip.employee_id for slip in slips if slip.employee_id})
        running = {}
        if employee_ids:
            contracts = await (
                get_model("Contract")
                .filter(employee__in=employee_ids, state="Running")
                .order_by("date_start DESC", "id DESC")
                .all()
            )
            for contract in contracts:
                running.setdefault(contract.employee_id, contract)
        await self.fetch_related("contract")
        for slip in slips:
            held = slip.contract
            if held and held.employee_id != slip.employee_id:
                held = None  # another employee's contract never stays on this slip
            slip.contract = running.get(slip.employee_id) or held

    @Model.calculate("employee", "contract", "date_from", "date_to")
    async def compute_basis(self):
        """The period's days and hours, from the declared inputs of the same codes — one
        answer for the draft on screen and the figures Compute works with."""
        providers = [d for d in get_model("Payslip")._input_defs() if d.code in _BASIS_INPUTS]
        await self.fetch_related("employee", "contract", "contract__work_schedule")
        for slip in self:
            ctx = {}
            d_from, d_to = _as_date(slip.date_from), _as_date(slip.date_to)
            if slip.employee and slip.contract and d_from and d_to and d_from <= d_to:
                memo = {}
                for d in providers:
                    ctx[d.code] = await d.provider(slip, slip.contract, ctx, memo)
            slip.working_days = ctx.get("working_days", 0.0)
            slip.paid_days = ctx.get("paid_days", 0.0)
            slip.worked_hours = ctx.get("worked_hours", 0.0)
            slip.overtime_hours = ctx.get("overtime_hours", 0.0)

    @Model.calculate("company")
    async def compute_currency(self):
        """The company's payroll currency. A slip with no company yet keeps its own."""
        Configuration = get_model("Configuration")
        company_ids = sorted({slip.company_id for slip in self if slip.company_id})
        by_company = {cid: await Configuration.get_config("payroll_currency", cid) for cid in company_ids}
        currencies = {
            c.id: c for c in await get_model("Currency").filter(
                id__in=[cid for cid in by_company.values() if cid]
            ).all()
        } if any(by_company.values()) else {}
        for slip in self:
            currency = currencies.get(by_company.get(slip.company_id))
            if currency is not None:
                slip.currency = currency

    @Model.calculate("contract", "currency")
    async def compute_pay_currency(self):
        """The contract's currency — the one its salary is stated, and its net paid, in. A
        slip with no contract takes its own payroll currency."""
        await self.fetch_related("contract", "contract__currency", "currency")
        for slip in self:
            contract = slip.contract
            slip.pay_currency = contract.currency if contract and contract.currency_id else slip.currency

    @Model.calculate("net", "pay_rate", "pay_currency")
    async def compute_pay_amount(self):
        await self.fetch_related("pay_currency")
        # The record's own net, converted at the record's own rate (fixed at compute).
        for record in self:
            record.pay_amount = round_money(record.net * (record.pay_rate or 1.0), record.pay_currency)

    @Model.calculate("currency", "pay_currency")
    async def compute_paid_in_other_currency(self):
        for slip in self:
            slip.paid_in_other_currency = bool(
                slip.pay_currency_id and slip.currency_id and slip.pay_currency_id != slip.currency_id
            )

    # ---- input helpers ------------------------------------------------------

    async def _working_days(self, schedule, company_id, d_from, d_to):
        if not schedule:
            return 0
        calendar = await schedule.working_calendar(company=company_id)
        return calendar.count_days(d_from, d_to)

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

    async def _unpaid_time_off_days(self, emp_id, d_from, d_to, whole_days_only=False):
        """Days of the period not paid because of time off — see `_time_off_unpaid`."""
        await self.fetch_related("employee", "contract", "contract__work_schedule")
        employee, contract = self.employee, self.contract
        schedule = contract.work_schedule if contract else None
        start = await self._tenure_start(contract) if contract else None
        share, whole = await _time_off_unpaid(employee, start, schedule, self.company_id, d_from, d_to)
        return whole if whole_days_only else share

    async def _worked_hours(self, emp_id, d_from, d_to):
        Attendance = get_model("Attendance")
        atts = await Attendance.filter(employee=emp_id).all()
        total = 0.0
        for a in atts:
            ci = a.check_in
            ci_date = ci.date() if hasattr(ci, "date") else _as_date(str(ci)[:10])
            if ci_date and d_from <= ci_date <= d_to:
                total += a.worked_hours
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
            h = o.hours
            hours += h
            amount += h * mult * hourly_rate
            if o.category and o.category.code:
                per_tier[o.category.code] = per_tier.get(o.category.code, 0.0) + h
        return hours, amount, per_tier

    def _hourly_rate(cls, contract, scheduled_hours):
        """Hourly rate used to value overtime. An Hourly wage is the rate directly;
        Monthly/Annual wages are spread over the period's scheduled hours."""
        wage = contract.wage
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
        wage = contract.wage
        if contract.wage_type == "Hourly":
            return 0.0  # no monthly figure; use hourly_rate
        monthly = wage / 12.0 if contract.wage_type == "Annual" else wage
        return monthly / 30.0

    async def _years_of_service(self, contract, as_of):
        """Tenure in years from the employee's hire date to `as_of` — the basis for a
        termination/gratuity formula."""
        start = await self._tenure_start(contract)
        if not start or not as_of:
            return 0.0
        return max(0.0, (as_of - start).days / 365.25)

    async def _tenure_start(cls, contract):
        """When service began: the employee's Date of Joining — the one start of service,
        which time off accrues from too. (It used to fall back to the contract's start, so
        an employee with no joining date had tenure for gratuity and none for leave.)"""
        await contract.fetch_related("employee")
        return _as_date(contract.employee.hire_date) if contract.employee else None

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
            InputDef("basic_wage", "Basic Wage", "The contract's Basic line plus every component its structure counts as basic wage — by law or by company policy. What end-of-service and leave pay are reckoned on", cls._in_basic_wage),
            InputDef("working_days", "Working Days", "Scheduled working days in the period", cls._in_working_days),
            InputDef("unpaid_time_off_days", "Unpaid Time Off Days", "Working days of the period not paid because of time off — a half-paid sick day counts a half", cls._in_unpaid_time_off_days),
            InputDef("paid_days", "Paid Days", "Working days minus unpaid time off", cls._in_paid_days),
            InputDef("worked_hours", "Worked Hours", "Hours clocked from attendance", cls._in_worked_hours),
            InputDef("scheduled_hours", "Scheduled Hours", "Hours the schedule expects in the period", cls._in_scheduled_hours),
            InputDef("hourly_rate", "Hourly Rate", "Wage spread over scheduled hours (overtime base)", cls._in_hourly_rate),
            InputDef("daily_rate", "Daily Rate", "Monthly wage / 30 — leave-salary / gratuity base", cls._in_daily_rate),
            InputDef("years_of_service", "Years of Service", "Tenure from hire date — termination/gratuity base", cls._in_years_of_service),
            InputDef("service_days", "Service Days", "Calendar days from the employee's start to the payslip's end — for a law that counts service in days (the UAE's 365-day year)", cls._in_service_days),
            InputDef("unpaid_service_days", "Unpaid Days in Service", "Approved unpaid time off since the employee's start — days a law may exclude from service", cls._in_unpaid_service_days),
            InputDef("is_national", "Is National", "1 if the employee's nationality is the company's country, else 0 — national-vs-expat contributions", cls._in_is_national),
            InputDef("period", "Period", "The payslip's end date as a number, YYYYMMDD — for rates that change on a date (a rate table keyed on it)", cls._in_period),
            InputDef("si_registration", "Social Insurance Registration", "The employee's first social insurance registration as YYYYMMDD, 0 when not recorded", cls._in_si_registration),
            InputDef("si_wage", "Social Insurance Wage", "The wage registered with the social insurance authority (the contract's Social Insurance Wage), 0 when not set", cls._in_si_wage),
            InputDef("si_wage_set", "Social Insurance Wage Set", "1 when the contract states a Social Insurance Wage, else 0 — contribute on it, else on the contract's figures", cls._in_si_wage_set),
            InputDef("is_resignation", "Is Resignation", "1 on a termination settlement whose departure reason is Resignation, else 0", cls._in_is_resignation),
            InputDef("time_off_days", "Time Off Days", "Days being settled on an encashment / advance", cls._in_time_off_days),
            InputDef("leave_advance_pay", "Leave Salary for the Leave", "Leave Advance: the fixed monthly pay the leave's days would have earned, month by month — 0 on any other payslip", cls._in_leave_advance_pay),
            InputDef("overtime_hours", "Overtime Hours", "Approved overtime hours in the period", cls._in_overtime_hours),
            InputDef("overtime_amount", "Overtime Pay", "Approved overtime valued at category multiplier × hourly rate", cls._in_overtime_amount),
        ]

    async def _in_wage(cls, slip, contract, ctx, memo):
        return contract.wage * memo["rate"]

    async def _in_basic_wage(cls, slip, contract, ctx, memo):
        return await cls._basic_wage(contract, memo["rate"])

    async def _basic_wage(cls, contract, rate):
        """The contract's own figures for Basic and every component its monthly structure
        counts as basic wage (by law or by the company), each counted once, in the payroll
        currency (`rate`: `Contract.payroll_rate`). Read from the CONTRACT, so a settlement
        on another structure reckons on the same figure."""
        amounts = await cls._contract_amounts(contract, rate)
        await contract.fetch_related("salary_structure")
        structure = contract.salary_structure
        codes = {"basic"}
        if structure:
            await structure.fetch_related("basic_wage_components", "extra_basic_wage_components")
            for component in list(structure.basic_wage_components or []) + list(structure.extra_basic_wage_components or []):
                if component.code:
                    codes.add(component.code)
        return round_money(sum(amounts.get(code, 0.0) for code in codes), await contract.payroll_currency())

    async def _in_working_days(cls, slip, contract, ctx, memo):
        return float(await slip._working_days(contract.work_schedule, slip.company_id, _as_date(slip.date_from), _as_date(slip.date_to)))

    async def _in_unpaid_time_off_days(cls, slip, contract, ctx, memo):
        return float(await slip._unpaid_time_off_days(slip.employee_id, _as_date(slip.date_from), _as_date(slip.date_to)))

    async def _in_paid_days(cls, slip, contract, ctx, memo):
        return max(0.0, ctx.get("working_days", 0.0) - ctx.get("unpaid_time_off_days", 0.0))

    async def _in_worked_hours(cls, slip, contract, ctx, memo):
        return float(await slip._worked_hours(slip.employee_id, _as_date(slip.date_from), _as_date(slip.date_to)))

    async def _in_scheduled_hours(cls, slip, contract, ctx, memo):
        return round(await slip._expected_hours(contract.work_schedule, slip.company_id, _as_date(slip.date_from), _as_date(slip.date_to)), 2)

    async def _in_hourly_rate(cls, slip, contract, ctx, memo):
        return round(cls._hourly_rate(contract, ctx.get("scheduled_hours", 0.0)) * memo["rate"], 4)

    async def _in_daily_rate(cls, slip, contract, ctx, memo):
        return round(cls._daily_rate(contract) * memo["rate"], 4)

    async def _in_years_of_service(cls, slip, contract, ctx, memo):
        return round(await slip._years_of_service(contract, _as_date(slip.date_to)), 2)

    async def _in_service_days(cls, slip, contract, ctx, memo):
        start = await cls._tenure_start(contract)
        end = _as_date(slip.date_to)
        return float(max(0, (end - start).days)) if start and end else 0.0

    async def _in_unpaid_service_days(cls, slip, contract, ctx, memo):
        start = await cls._tenure_start(contract)
        if not start:
            return 0.0
        return float(await slip._unpaid_time_off_days(slip.employee_id, start, _as_date(slip.date_to), whole_days_only=True))

    async def _in_period(cls, slip, contract, ctx, memo):
        return _date_number(_as_date(slip.date_to))

    async def _in_si_registration(cls, slip, contract, ctx, memo):
        await slip.fetch_related("employee")
        return _date_number(slip.employee.social_insurance_date if slip.employee else None)

    async def _in_si_wage(cls, slip, contract, ctx, memo):
        return float(contract.social_insurance_wage or 0.0) * memo["rate"]

    async def _in_si_wage_set(cls, slip, contract, ctx, memo):
        return 0.0 if contract.social_insurance_wage is None else 1.0

    async def _in_is_resignation(cls, slip, contract, ctx, memo):
        return 1.0 if slip.departure_reason == "Resignation" else 0.0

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

    async def _in_time_off_days(cls, slip, contract, ctx, memo):
        return float(slip.time_off_days)

    async def _in_leave_advance_pay(cls, slip, contract, ctx, memo):
        if slip.settlement_type != "Leave Advance":
            return 0.0
        return await cls._leave_advance_pay(
            contract, slip.company_id, _as_date(slip.date_from), _as_date(slip.date_to), memo["rate"]
        )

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
        # Valued at `hourly_rate`, which is already in the payroll currency.
        _hours, amount, _tiers = await cls._overtime_cached(slip, ctx, memo)
        return round_money(amount, slip.currency)

    async def _payslip_functions(cls, contract, ctx, d_from, d_to, slip):
        """Functions a formula may call for THIS payslip, built once per compute.

        The extension seam for rules that do not fit a formula: a localization overrides
        this, calls super() and adds its own — Singapore's CPF, which needs the employee's
        age and residency, the wages of earlier payslips this year and CPF's own rounding.
        `ctx` is the formula namespace itself, filled in as each component computes, so a
        function called by a later component sees the earlier ones. `slip` is None on a
        contract preview or a benefit-obligation measurement. Declare every name in
        `_payslip_function_docs`, which the formula check and the editor read.
        """
        return _service_functions(await cls._tenure_start(contract), d_to)

    async def _year_to_date(cls, employee_id, year_start, before, fields):
        """The employee's year so far, as `{key: total}` for `fields` (`{key: field name}`):
        what was paid, taxed or charged from `year_start` up to the payslip starting on
        `before` — THE year-to-date answer, which every rule that reads one calls.

        The year's latest `PayrollYearOpening` dated before `before` states the year up to
        the end of its date (pay from a previous employer or a previous system). Computed
        and locked payslips of the year that start after it add to it; those that start on
        or before it are already in it. With no opening, the year is the payslips alone.
        Each field names a number that exists on both models, under the same name."""
        names = list(fields.values())
        # Read as plain rows: the field names are the caller's, so they are looked up by name.
        opening = await get_model("PayrollYearOpening").filter(
            employee=employee_id, date__gte=year_start, date__lt=before,
        ).order_by("date DESC", "id DESC").values("date", *names).first()
        slips = cls.filter(
            employee=employee_id, state__in=["Computed", "Locked"],
            date_from__gte=year_start, date_to__lt=before,
        )
        if opening is not None:
            slips = slips.filter(date_from__gt=opening["date"])
        earlier = await slips.values(*names).all()
        rows = earlier + ([opening] if opening is not None else [])
        # Plain rows carry the database's Decimal; the rules work in floats.
        return {key: sum(float(row[name]) for row in rows) for key, name in fields.items()}

    def _payslip_function_docs(cls):
        """(signature, name, description) of every function `_payslip_functions` provides."""
        return [(
            "service_years_before(YYYYMMDD)", "service_years_before",
            t("Years of service up to that date, or up to the payslip date if earlier"),
        )]

    async def _contract_amounts(cls, contract, rate):
        """{component code: amount} for the contract's FIXED salary lines — the figures the
        contract itself states — in the payroll currency (`rate`: `Contract.payroll_rate`).
        Formula rows are derived, not stated, so they are left to the structure that
        computes them. A contract not yet saved has no lines to read."""
        if not contract.id:
            return {}
        await contract.fetch_related("salary_lines", "salary_lines__component")
        return {
            line.component.code: line.amount * rate
            for line in (contract.salary_lines or [])
            if line.component and line.component.code and line.component.amount_type == "Fixed"
        }

    async def _build_context(cls, slip, contract):
        """Resolve the declared inputs into the formula namespace. Inputs are computed
        in declaration order so later ones (paid_days, overtime_amount) can read earlier
        results from ctx."""
        # Every figure the contract states goes in at ONE rate — the period's last day —
        # and providers read it here rather than each finding its own.
        ctx, memo = {}, {"rate": await contract.payroll_rate(_as_date(slip.date_to))}
        for d in cls._input_defs():
            ctx[d.code] = await d.provider(slip, contract, ctx, memo)
        # Merge this payslip's miscellaneous inputs (one-off bonus, commission, a
        # correction) into the namespace, keyed by their code — so a component can read
        # them like any other variable. Entered per payslip; last-write-wins, so a code
        # matching a declared input deliberately overrides it.
        # Every DECLARED input and overtime tier reads 0 unless this payslip has some — a
        # month with no bonus is the normal case, not an error. (They used to be absent,
        # so a bonus or ot_weekend component failed every payslip without one.)
        for code in await cls._declared_codes():
            ctx.setdefault(code, 0.0)
        # The contract's own figures (its basic, its housing) under their component codes.
        # The pay structure computes them again as it runs; a settlement structure (an
        # end-of-service award) has other components, and without these it could not
        # read the basic it is defined on — it had to guess a share of the wage.
        for code, amount in (await cls._contract_amounts(contract, memo["rate"])).items():
            ctx.setdefault(code, amount)
        await slip.fetch_related("inputs")
        for inp in (slip.inputs or []):
            if inp.code:
                ctx[inp.code] = inp.amount
        # Per-tier overtime hours, keyed ot_<category_code>, so a formula can pay a
        # single tier (e.g. ot_weekend) separately from the overtime_amount total.
        ot = memo.get("overtime")
        if ot:
            for code, hrs in ot[2].items():
                ctx[f"ot_{code}"] = round(hrs, 2)
        return ctx

    async def _declared_codes(cls):
        """The codes a formula may name beyond the built-in inputs and its structure's
        components: every active payslip input type, and every active overtime tier as
        ot_<code>. The ONE list — compute defaults them to 0, the formula editor offers
        them, and saving a component refuses anything outside it."""
        # Codes only — the vocabulary, not anyone's data. Read elevated so the check runs
        # for whoever is saving a component or computing a payslip.
        with elevate():
            types = await get_model("PayslipInputType").filter(active=True).all()
            tiers = await get_model("OvertimeCategory").filter(active=True).all()
        return [it.code for it in types] + [f"ot_{c.code}" for c in tiers if c.code]

    async def formula_vocabulary(cls, structure_id):
        """(variables, functions) a component formula in `structure_id` may reference —
        built from the same sources the compute binds, so a formula that saves can run."""
        variables = {d.code for d in cls._input_defs()} | set(await cls._declared_codes())
        variables |= set(await cls._contract_figure_codes())
        with elevate():
            if structure_id:
                components = await get_model("SalaryComponent").filter(structure=structure_id).all()
                variables |= {c.code for c in components if c.code}
            functions = set(await cls._build_functions()) | {name for _sig, name, _doc in cls._payslip_function_docs()}
        return variables, functions

    async def _contract_figure_codes(cls):
        """{code: name} of every FIXED component in any structure — the figures a contract
        states, which every formula can read (see `_contract_amounts`). A contract that
        lacks one fails the formula reading it, loudly, rather than reading zero."""
        with elevate():
            components = await get_model("SalaryComponent").filter(amount_type="Fixed").all()
        return {c.code: c.name for c in components if c.code}

    async def _build_functions(cls):
        """Expose every active TaxBracketTable as a formula function named by its code,
        e.g. uk_paye(base). Built fresh per compute so rate-table edits take effect."""
        BracketTable = get_model("TaxBracketTable")
        tables = await BracketTable.filter(active=True).prefetch_related("brackets").all()
        funcs = dict(_DEFAULT_FUNCTIONS)
        for t in tables:
            rows = sorted(
                [(b.from_amount, b.to_amount, b.rate or 0.0, b.formula or "") for b in (t.brackets or [])],
                key=lambda x: x[0],
            )
            funcs[t.code] = _make_bracket_fn(t.mode, rows)
        return funcs

    @Model.client_callable
    async def formula_namespace(cls):
        """The variables and functions a salary-component formula may use — served to
        the formula editor for autocomplete and a variable reference. Bracket tables
        appear as callable functions; everything in _input_defs as a variable."""
        variables = [{"code": d.code, "label": d.label, "description": d.description} for d in cls._input_defs()]
        for code, name in (await cls._contract_figure_codes()).items():
            variables.append({
                "code": code, "label": name,
                "description": t("The amount the employee's contract states for this component"),
            })
        with elevate():  # the vocabulary, readable by whoever writes a formula
            input_types = await get_model("PayslipInputType").filter(active=True).all()
        for it in input_types:
            variables.append({
                "code": it.code, "label": it.name,
                "description": t("Payslip input — 0 on a payslip that doesn't have one"),
            })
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
        functions += [
            {"code": signature, "label": name, "description": doc}
            for signature, name, doc in cls._payslip_function_docs()
        ]
        return {"variables": variables, "functions": functions}

    # ---- contract-form breakdown preview ------------------------------------

    async def _preview_context(cls, contract, rate, as_of=None, time_off_days=0.0):
        """A standard full-month formula context built from the contract alone — no period,
        leave or overtime. Mirrors the input codes the real compute exposes (with nominal
        days/hours so proration is 1), so the same component formulas run for a preview —
        in the payroll currency, like the real compute: the contract's figures go in at
        `rate` (`Contract.payroll_rate` on `as_of`).

        `as_of` dates the tenure (today by default) and `time_off_days` the days being
        settled — which is all a settlement formula reads, so the same context values a
        benefit obligation on any date (see `benefit_obligation`)."""
        await contract.fetch_related("employee", "company", "work_schedule")
        as_of = as_of or await company_today(contract.company_id)   # the employer's day
        wage = contract.wage * rate
        working, scheduled = 22.0, 176.0
        yos = 0.0
        start = await cls._tenure_start(contract)
        if start:
            yos = round(max(0.0, (as_of - start).days / 365.25), 2)
        is_national = 0.0
        if contract.employee and contract.company:
            await contract.employee.fetch_related("nationality")
            await contract.company.fetch_related("country")
            nat, country = contract.employee.nationality, contract.company.country
            if nat and country and nat.id == country.id:
                is_national = 1.0
        declared = {code: 0.0 for code in await cls._declared_codes()}
        return {
            **declared,
            # As in the real compute: the contract's figures under their component codes.
            **(await cls._contract_amounts(contract, rate)),
            "wage": wage,
            "basic_wage": await cls._basic_wage(contract, rate),
            "working_days": working, "paid_days": working,
            "unpaid_time_off_days": 0.0, "leave_advance_pay": 0.0,
            "worked_hours": scheduled, "scheduled_hours": scheduled,
            "hourly_rate": round(wage / scheduled, 4) if scheduled else 0.0,
            "daily_rate": round(cls._daily_rate(contract) * rate, 4),
            "years_of_service": yos, "is_national": is_national,
            "period": _date_number(as_of),
            "service_days": float(max(0, (as_of - start).days)) if start else 0.0,
            "unpaid_service_days": (await _time_off_unpaid(
                contract.employee, start, contract.work_schedule, contract.company_id, start, as_of
            ))[1] if start and contract.employee else 0.0,
            "si_registration": _date_number(contract.employee.social_insurance_date if contract.employee else None),
            "is_resignation": 0.0,
            "si_wage": float(contract.social_insurance_wage or 0.0) * rate,
            "si_wage_set": 0.0 if contract.social_insurance_wage is None else 1.0,
            "time_off_days": float(time_off_days or 0.0), "overtime_hours": 0.0, "overtime_amount": 0.0,
        }

    async def contract_breakdown(cls, contract, components):
        """Preview amount per component for the contract's salary grid: a Fixed component
        keeps its own per-employee amount (editable); every other basis is computed from
        the wage over a standard month, so the grid reads as the resulting breakdown.
        Later components see earlier ones in scope (tax on basic), like the real compute.

        Worked out in the payroll currency, as a payslip is — a bracket table's bands are in
        it — and shown in the contract's: each amount comes back out at the same rate."""
        await contract.fetch_related("currency")
        pay_currency = contract.currency  # the grid is in the contract's currency
        payroll_currency = await contract.payroll_currency()
        today = await company_today(contract.company_id)
        rate = await contract.payroll_rate(today)
        ctx = await cls._preview_context(contract, rate)
        funcs = {**(await cls._build_functions()),
                 **(await cls._payslip_functions(contract, ctx, today.replace(day=1), today, None))}
        out = {}
        for comp in sorted(components, key=lambda c: c.sequence):
            amount = round_money(
                await cls._component_amount(comp, ctx, funcs, {}, contract_rate=rate), payroll_currency
            )
            out[comp.id] = round_money(amount / rate, pay_currency)
            if comp.code:
                ctx[comp.code] = amount
        return out

    # ---- employee benefit obligations (IAS 19) -------------------------------
    #
    # Two benefits the payroll engine already pays out are OWED long before they are paid:
    # an end-of-service gratuity grows with every day of service, and untaken paid leave is
    # salary the company owes for days not yet taken. Each is measured here, from the very
    # structure that pays it out — so the obligation on the balance sheet and the amount a
    # settlement payslip eventually pays are one formula, never two that drift apart.
    #
    # The measurement is CONTINUOUS: it answers "what is owed as of this date" for any
    # date, from the tenure and leave balance on that date. Booking it is a true-up of one
    # provision balance to that answer (the accounting bridge), not a batch of accruals.

    async def _end_of_service_structure(cls, contract):
        """The gratuity structure the contract's own structure names, if any."""
        await contract.fetch_related("salary_structure")
        structure = contract.salary_structure
        if not structure or not structure.end_of_service_structure_id:
            return None
        return await get_model("SalaryStructure").filter(id=structure.end_of_service_structure_id).first()

    async def _leave_advance_structure(cls, contract):
        """The structure that values a leave salary advance for this contract: the one its
        own structure names, else the Leave Salary (Advance) structure this module ships."""
        await contract.fetch_related("salary_structure")
        structure = contract.salary_structure
        SalaryStructure = get_model("SalaryStructure")
        if structure and structure.leave_advance_structure_id:
            return await SalaryStructure.filter(id=structure.leave_advance_structure_id).first()
        return await SalaryStructure.filter(identifier="hr_payroll_leave_advance_structure").first()

    async def _leave_salary_structure(cls, contract):
        """The structure that pays out untaken leave for this contract: the one its own
        structure names, else the Leave Encashment structure this module ships."""
        await contract.fetch_related("salary_structure")
        structure = contract.salary_structure
        if structure and structure.leave_salary_structure_id:
            return await get_model("SalaryStructure").filter(id=structure.leave_salary_structure_id).first()
        return await get_model("SalaryStructure").filter(identifier="hr_payroll_encashment_structure").first()

    async def _liability_leave_days(cls, employee, as_of):
        """Untaken days of every paid leave type that accrues a liability, as of `as_of`.
        A negative balance (leave taken in advance) owes nothing back, so it counts as 0."""
        types = await get_model("TimeOffType").filter(accrue_liability=True, is_paid=True).all()
        days = 0.0
        for leave_type in types:
            days += max(0.0, await leave_type.balance_for(employee, as_of))
        return round(days, 2)

    async def benefit_obligation(cls, contract, kind, as_of):
        """What `contract`'s employee is owed for `kind` ("End of Service" / "Leave") as of
        `as_of`, in the PAYROLL currency (`Contract.payroll_currency`) — the structure that
        would settle it, run on that day's tenure and leave balance, as the settlement
        payslip will. 0.0 when nothing is modelled for it."""
        payroll_currency = await contract.payroll_currency()
        await contract.fetch_related("employee")
        # No salary on the contract, nothing it can be owed: measured as 0 rather than
        # running formulas over a missing wage (and stopping a whole company's valuation).
        if not contract.wage:
            return 0.0
        if kind == "End of Service":
            structure = await cls._end_of_service_structure(contract)
            time_off_days = 0.0
        elif kind == "Leave":
            structure = await cls._leave_salary_structure(contract)
            time_off_days = await cls._liability_leave_days(contract.employee, as_of) if contract.employee else 0.0
            if not time_off_days:
                return 0.0
        else:
            raise InternalError("Unknown benefit obligation kind.")
        if not structure:
            return 0.0
        await structure.fetch_related("components")
        rate = await contract.payroll_rate(as_of)
        ctx = await cls._preview_context(contract, rate, as_of=as_of, time_off_days=time_off_days)
        funcs = {**(await cls._build_functions()),
                 **(await cls._payslip_functions(contract, ctx, as_of.replace(day=1), as_of, None))}
        total = 0.0
        for comp in sorted(structure.components or [], key=lambda c: c.sequence):
            amount = round_money(
                await cls._component_amount(comp, ctx, funcs, {}, contract_rate=rate), payroll_currency
            )
            if comp.code:
                ctx[comp.code] = amount
            if comp.component_type in ("Base", "Allowance"):
                total += amount
        return round_money(total, payroll_currency)

    async def settled_obligation(self):
        """Which benefit obligation this payslip pays out, if any: a Termination slip run on
        the contract's end-of-service structure settles the gratuity; a Leave Encashment
        settles the leave liability. Anything else is ordinary pay for the period."""
        if self.settlement_type == "Leave Encashment":
            return "Leave"
        if self.settlement_type == "Termination" and self.salary_structure_id:
            await self.fetch_related("contract")
            if self.contract:
                eos = await self._end_of_service_structure(self.contract)
                if eos and eos.id == self.salary_structure_id:
                    return "End of Service"
        return None

    # ---- leave salary advance -------------------------------------------------
    #
    # A leave salary advance is salary paid EARLY, not extra salary. Approving time off whose
    # type pays one creates an off-cycle payslip for the leave's days right away — the leave's
    # start decides when the money is due, not the payroll calendar. The payslips covering
    # the leave then pay the period as usual and take the advance back, a share per period.
    #
    # Recovering what was advanced — rather than not paying the leave days a second time —
    # is what makes the two cancel EXACTLY whatever basis the advance was calculated on, and
    # keeps working when the time off is cancelled afterwards: the money was still paid, so
    # it is still recovered, and an advance that is itself cancelled is handed back.

    async def _fixed_monthly_pay(cls, contract, as_of, rate):
        """What the contract's own structure pays for a full month with no time off, no
        overtime and no one-off inputs: its Base and Allowance components over a standard
        month — the pay a day of paid leave takes the place of. In the payroll currency, the
        contract's figures taken in at `rate`."""
        payroll_currency = await contract.payroll_currency()
        await contract.fetch_related("salary_structure", "salary_lines")
        structure = contract.salary_structure
        if not structure:
            return 0.0
        await structure.fetch_related("components")
        ctx = await cls._preview_context(contract, rate, as_of=as_of)
        funcs = {**(await cls._build_functions()),
                 **(await cls._payslip_functions(contract, ctx, as_of.replace(day=1), as_of, None))}
        overrides = {line.component_id: line for line in (contract.salary_lines or [])}
        total = 0.0
        for comp in sorted(structure.components or [], key=lambda c: c.sequence):
            amount = round_money(
                await cls._component_amount(comp, ctx, funcs, overrides, contract_rate=rate), payroll_currency
            )
            if comp.code:
                ctx[comp.code] = amount
            if comp.component_type in ("Base", "Allowance"):
                total += amount
        return round_money(total, payroll_currency)

    async def _leave_advance_pay(cls, contract, company_id, d_from, d_to, rate):
        """The fixed pay the days of [d_from, d_to] would have earned, month by month: each
        month's fixed pay × the share of that month's working days the leave covers — the
        proration a monthly payslip applies — so a month spent wholly on leave is advanced
        its whole pay. An hourly contract is paid its rate for the scheduled hours. In the
        payroll currency, the contract's figures taken in at `rate` — the advance's own, so
        one advance is valued at one rate whichever months it spans."""
        payroll_currency = await contract.payroll_currency()
        await contract.fetch_related("work_schedule")
        schedule = contract.work_schedule
        if contract.wage_type == "Hourly":
            days = await _scheduled_minutes(schedule, company_id, d_from, d_to)
            return round_money(contract.wage * rate * sum(minutes for _day, minutes in days) / 60.0, payroll_currency)
        monthly = await cls._fixed_monthly_pay(contract, d_from, rate)
        if not monthly:
            return 0.0
        total, start = 0.0, d_from
        while start <= d_to:
            month_end = _month_end(start)
            segment_end = min(d_to, month_end)
            in_month = len(await _scheduled_minutes(schedule, company_id, start.replace(day=1), month_end))
            on_leave = len(await _scheduled_minutes(schedule, company_id, start, segment_end))
            if in_month:
                total += monthly * on_leave / in_month
            start = segment_end + timedelta(days=1)
        return round_money(total, payroll_currency)

    async def _leave_advance_vals(cls, employee, request_ref, structure=None, exclude_id=None):
        """What a Leave Advance payslip takes from the time off it pays: its period, type and
        days, and when it must be paid. DERIVED, so they are written over whatever the caller
        sent — an advance whose dates disagreed with its time off would recover the wrong
        periods. Refuses time off that is not approved, belongs to someone else, or already
        has a live advance."""
        rid = request_ref if isinstance(request_ref, int) else request_ref.id
        request = await get_model("TimeOffRequest").filter(id=rid).prefetch_related("employee").first()
        if not request or request.state != "Approved":
            raise ValidationError(t(
                "A leave salary advance pays approved time off. Approve the time off first."
            ))
        employee_id = employee if isinstance(employee, int) or employee is None else employee.id
        if employee_id and employee_id != request.employee_id:
            raise ValidationError(t("This time off belongs to another employee."))
        live = cls.filter(
            Q(time_off_request__id=rid) & Q(settlement_type="Leave Advance")
            & Q(state__in=["Draft", "Computed", "Locked"])
        )
        if exclude_id:
            live = live.filter(~Q(id=exclude_id))
        if await live.first():
            raise ValidationError(t("This time off already has a leave salary advance."))
        if not structure:
            contract = await get_model("Contract").filter(
                employee=request.employee_id, state="Running"
            ).order_by("date_start DESC", "id DESC").first()
            if contract:
                resolved = await cls._leave_advance_structure(contract)
            else:
                resolved = await get_model("SalaryStructure").filter(
                    identifier="hr_payroll_leave_advance_structure"
                ).first()
            structure = resolved.id if resolved else None
        date_from, date_to = _as_date(request.date_from), _as_date(request.date_to)
        await request.employee.fetch_related("work_schedule")
        return {
            "employee": request.employee_id,
            "date_from": date_from,
            "date_to": date_to,
            "time_off_type": request.time_off_type_id,
            "time_off_days": request.duration,
            "salary_structure": structure,
            "payment_due": await cls._last_working_day_before(
                request.employee.work_schedule, request.company_id, date_from
            ),
        }

    async def _last_working_day_before(cls, schedule, company_id, day):
        """The last day before `day` that the schedule works, looking back up to a month
        (the day before, without a schedule or when none is found)."""
        before = day - timedelta(days=1)
        days = await _scheduled_minutes(schedule, company_id, day - timedelta(days=31), before)
        return days[-1][0] if days else before

    async def create(cls, records):
        for record in records:
            if record.get("settlement_type") == "Leave Advance" and record.get("time_off_request"):
                record.update(await cls._leave_advance_vals(
                    record.get("employee"), record["time_off_request"],
                    structure=record.get("salary_structure"),
                ))
        result = await super().create(records)
        await cls._gather_period_inputs(list(result))
        return result

    async def update(cls, records, **vals):
        """Re-derive an advance's period when the time off it pays changes (see create)."""
        if vals.get("time_off_request"):
            advances = [
                r for r in records
                if vals.get("settlement_type", r.settlement_type) == "Leave Advance"
            ]
            if len(advances) > 1:
                raise UserError(t("Link time off to one leave salary advance at a time."))
            if advances:
                slip = advances[0]
                vals.update(await cls._leave_advance_vals(
                    vals.get("employee") or slip.employee_id, vals["time_off_request"],
                    structure=vals.get("salary_structure") or slip.salary_structure_id,
                    exclude_id=slip.id,
                ))
        result = await super().update(records, **vals)
        if _PERIOD_KEYS.intersection(vals):
            await cls._gather_period_inputs(records)
        return result

    async def create_leave_advances(cls, requests):
        """Create the leave salary advance for each newly approved request that earns one.

        Called at approval, because the money is due before the leave starts whenever the
        next payroll run happens to be. Skipped, deliberately: time off that has already
        started (its days are simply paid on that month's payslip), an employee with no
        running contract (nobody on payroll to pay), and time off that already has a live
        advance (approved again after a change — the advance that was finalised stands, and
        any days it does not cover are paid as usual).

        The approver is a manager, not payroll, so the payslip is written as a trusted side
        effect of the approval. It is computed straight away; a structure that fails to
        compute leaves it in Draft, where payroll sees the error when they compute it, rather
        than blocking the approval.
        """
        Contract = get_model("Contract")
        created = []
        for request in requests:
            await request.fetch_related("time_off_type")
            leave_type = request.time_off_type
            if not leave_type or not leave_type.is_paid or leave_type.unit != "Day":
                continue
            policy = leave_type.leave_salary_advance
            if policy == "Never" or (policy == "On Request" and not request.pay_salary_in_advance):
                continue
            if request.duration < leave_type.leave_advance_min_days:
                continue
            if _as_date(request.date_from) < await company_today(request.company_id):
                continue   # already started, on the employer's day
            with elevate():
                if await cls.filter(
                    Q(time_off_request__id=request.id) & Q(settlement_type="Leave Advance")
                    & Q(state__in=["Draft", "Computed", "Locked"])
                ).first():
                    continue
                contract = await Contract.filter(
                    employee=request.employee_id, state="Running"
                ).order_by("date_start DESC", "id DESC").first()
                if not contract:
                    continue
                slip = (await cls.create(
                    employee=request.employee_id, contract=contract.id,
                    settlement_type="Leave Advance", time_off_request=request.id,
                ))[0]
                try:
                    async with savepoint():
                        await cls._compute_one(slip)
                except (UserError, ValidationError):
                    logger.warning("Leave advance payslip %s left in draft: it did not compute", slip.id)
                await cls._schedule_leave_advance_activity(slip)
            created.append(slip)
        return created

    async def _schedule_leave_advance_activity(cls, slip):
        """A to-do for whoever handles leave advances, due when the money is: the payroll
        overview lists every advance either way, this puts it in someone's own queue."""
        user_id = await get_model("Configuration").get_config(
            "payroll_leave_advance_user", slip.company_id
        )
        if not user_id:
            return
        assignee = await get_model("User").filter(id=user_id).first()
        if not assignee:
            return
        await slip.fetch_related("employee")
        # Saved once and read by one person, so written in THEIR language; the due date is
        # the activity's own deadline, formatted for whoever reads it.
        from fullfinity.engine.jinja_filters import get_language_locale

        code, _direction = await get_language_locale(env_ctx.get(), language_id=assignee.language_id)
        token = language_ctx.set(code)
        try:
            name = t("Pay leave salary in advance: {employee}", employee=slip.employee.name)
            description = t(
                "{employee}'s time off has been approved and its salary is due before it starts. "
                "Compute and lock the payslip, then pay it.",
                employee=slip.employee.name,
            )
        finally:
            language_ctx.reset(token)
        await get_model("Activity").create(
            name=name,
            description=description,
            activity_type=await get_model("ActivityType").resolve_shipped("activity_to_do"),
            model="Payslip",
            record=slip.id,
            deadline=slip.payment_due or await company_today(slip.company_id),
            assigned_to=assignee,
        )

    async def withdraw_leave_advances(cls, requests):
        """The time off was refused or reopened: an advance not finalised yet goes with it.
        A locked one stays — it is the record behind a payment — and the payslips covering
        its period recover it whether or not the leave goes ahead."""
        with elevate():
            slips = await cls.filter(
                Q(time_off_request__id__in=[r.id for r in requests])
                & Q(settlement_type="Leave Advance") & Q(state__in=["Draft", "Computed"])
            ).all()
            if not slips:
                return
            activities = await get_model("Activity").filter(
                Q(model="Payslip") & Q(record__in=[s.id for s in slips])
            ).all()
            if activities:
                await get_model("Activity").delete(activities)
            await cls.delete(slips)

    async def _close_leave_advance_activities(cls, slips):
        """An advance that has been paid in full has done its job: its to-do is done."""
        ids = [s.id for s in slips if s.settlement_type == "Leave Advance"]
        if not ids:
            return
        with elevate():
            open_ones = await get_model("Activity").filter(
                Q(model="Payslip") & Q(record__in=ids) & Q(done=False)
            ).all()
            for activity in open_ones:
                await activity.action_done()

    async def _leave_day_weights(cls, advance):
        """{day: weight} for each working day an advance paid for, weighted the way
        `_leave_advance_pay` valued it: one day is 1/(working days in its month) of that
        month's pay. Recovering in proportion to these weights takes back from each month
        exactly what was advanced for it — even when the months have different numbers of
        working days, and whatever formula the advance used, in proportion."""
        schedule = advance.contract.work_schedule if advance.contract else None
        d_from, d_to = _as_date(advance.date_from), _as_date(advance.date_to)
        days = [d for d, _m in await _scheduled_minutes(schedule, advance.company_id, d_from, d_to)]
        per_month = {}
        for day in days:
            key = (day.year, day.month)
            if key not in per_month:
                per_month[key] = len(await _scheduled_minutes(
                    schedule, advance.company_id, day.replace(day=1), _month_end(day)
                )) or 1
        return {day: 1.0 / per_month[(day.year, day.month)] for day in days}

    async def _leave_advance_recoveries(cls, slip, available):
        """[(advance, amount)] — what this payslip takes back of salary paid in advance.

        Per locked advance of the employee: this payslip's period share of it, plus whatever
        an earlier payslip could not recover, never more than is still outstanding across
        every payslip — so payslips computed out of order cannot recover the same share
        twice. A termination takes everything still outstanding. Shares follow the advance's
        own working days, so a leave spanning two months is recovered in two parts.

        Recovery never takes the net below zero (a month spent wholly on leave still owes its
        contributions); the rest is recovered on the next payslip. An advance cancelled after
        part of it was recovered comes back as a negative amount — handed back.
        """
        if slip.settlement_type not in ("Regular", "Termination"):
            return []
        PayslipLine = get_model("PayslipLine")
        advances = await cls.filter(
            Q(employee__id=slip.employee_id) & Q(settlement_type="Leave Advance")
            & Q(state__in=["Locked", "Cancelled"])
        ).prefetch_related("contract", "contract__work_schedule").all()
        if not advances:
            return []
        lines = await PayslipLine.filter(
            Q(leave_advance__id__in=[a.id for a in advances])
            & Q(payslip__state__in=["Computed", "Locked"]) & ~Q(payslip__id=slip.id)
        ).prefetch_related("payslip").all()
        period_from, period_to = _as_date(slip.date_from), _as_date(slip.date_to)
        await slip.fetch_related("currency")
        currency = slip.currency  # every amount here is in the payslip's currency

        async def here(amount, from_currency_id):
            # Payslips are all in the payroll currency, so this is a no-op — except across a
            # change of it (or an advance computed before payroll had one currency): an
            # advance and the payslips recovering it may then be in different money.
            return await amount_in(amount, from_currency_id, currency, slip.company_id, period_to)

        wanted = []
        for advance in advances:
            mine = [line for line in lines if line.leave_advance_id == advance.id]
            signed = [
                (line, await here(
                    line.amount if line.component_type == "Deduction" else -line.amount,
                    line.payslip.currency_id,
                ))
                for line in mine
            ]
            recovered = sum(amount for _line, amount in signed)
            earlier = sum(
                amount for line, amount in signed
                if _as_date(line.payslip.date_to) < period_from
            )
            if advance.state == "Cancelled":
                if money_is_zero(recovered, currency):
                    continue
                total = before = through = 0.0
            else:
                total = await here(advance.gross, advance.currency_id)
                weights = await cls._leave_day_weights(advance)
                weight = sum(weights.values()) or 1.0
                before = total * sum(w for d, w in weights.items() if d < period_from) / weight
                through = total * sum(w for d, w in weights.items() if d <= period_to) / weight
            outstanding = total - recovered
            if slip.settlement_type == "Termination":
                amount = outstanding
            else:
                catch_up = max(0.0, before - earlier)
                amount = min(through - before + catch_up, outstanding)
            amount = round_money(amount, currency)
            if not money_is_zero(amount, currency):
                wanted.append((advance, amount))

        # Hand back first — it adds to what the net can bear — then recover.
        result = []
        for advance, amount in sorted(wanted, key=lambda pair: pair[1]):
            if amount > 0:
                amount = round_money(min(amount, max(0.0, available)), currency)
                if amount <= 0:
                    continue
            available = round_money(available - amount, currency)
            result.append((advance, amount))
        return result

    # ---- compute ------------------------------------------------------------

    async def _compute_one(cls, slip):
        PayslipLine = get_model("PayslipLine")
        # A locked payslip's figures are what was posted and paid. Recomputing one would
        # rewrite them underneath its journal entry — the slip would say one thing and the
        # books another — so it is refused; cancelling the slip is the way to change it.
        if slip.state in ("Locked", "Cancelled"):
            raise UserError(t(
                "A locked or cancelled payslip can't be recomputed. Cancel it and reset it to "
                "draft to correct it."
            ))
        await slip.fetch_related("contract", "employee", "salary_structure", "currency")
        contract = slip.contract
        if not contract:
            raise UserError("This payslip has no contract to compute from.")
        # What the period brought in since the payslip was saved — overtime approved, a
        # commission confirmed — and the basis it changes, before the formulas read either.
        await cls._gather_period_inputs([slip])
        await cls.recompute([slip], *_BASIS_FIELDS)
        await contract.fetch_related("salary_structure", "work_schedule", "salary_lines", "currency")
        # The payroll currency, read again at every compute: a draft made before the
        # company's Payroll Currency was set (or changed) is worked out in the current one.
        # Every figure is stated to its own step: a dinar keeps its fils.
        currency = await contract.payroll_currency() or slip.currency
        # The contract's figures go in at the period's last day, and the net comes out at it.
        rate = await contract.payroll_rate(_as_date(slip.date_to))
        if currency.id != slip.currency_id or contract.currency_id != slip.pay_currency_id:
            with elevate():
                await cls.update([slip], currency=currency.id, pay_currency=contract.currency_id)
        # A settlement overrides the contract's monthly structure with its own
        # (gratuity / encashment / leave-advance) structure.
        structure = slip.salary_structure or contract.salary_structure
        if not structure:
            raise UserError("This payslip has no salary structure to compute from.")
        await structure.fetch_related("components")
        components = sorted(structure.components or [], key=lambda c: c.sequence)

        ctx = await cls._build_context(slip, contract)
        funcs = {**(await cls._build_functions()),
                 **(await cls._payslip_functions(contract, ctx, _as_date(slip.date_from), _as_date(slip.date_to), slip))}
        # Per-contract overrides, keyed by component. A settlement uses a different
        # structure whose components aren't in the contract's lines, so the map simply
        # doesn't match them — no special-casing needed.
        overrides = {l.component_id: l for l in (contract.salary_lines or [])}

        # Replace existing lines (recompute is idempotent).
        old = await PayslipLine.filter(payslip=slip.id).all()
        if old:
            await PayslipLine.delete(old)

        gross = deductions = employer = 0.0
        for comp in components:
            amount = round_money(
                await cls._component_amount(comp, ctx, funcs, overrides, contract_rate=rate), currency
            )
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

        # Salary paid in advance for time off in this period is taken back here — after
        # the structure, so it is recovered from the pay the period actually earned.
        for advance, amount in await cls._leave_advance_recoveries(slip, round_money(gross - deductions, currency)):
            # Stored line labels are content read back, written in the source language
            # like the component names beside them.
            if amount > 0:
                await PayslipLine.create(
                    payslip=slip.id, code="leave_advance_recovery", name="Leave salary paid in advance",
                    component_type="Deduction", amount=amount, leave_advance=advance.id,
                )
                deductions += amount
            else:
                await PayslipLine.create(
                    payslip=slip.id, code="leave_advance_return", name="Leave salary advance returned",
                    component_type="Allowance", amount=-amount, leave_advance=advance.id,
                )
                gross += -amount

        # Money the company is owed back, taken from what is left after everything above —
        # an employee loan or salary advance (hr_advance_payroll). Each module answers for its
        # own and passes the rest on; recovery never takes the net below zero.
        for vals in await cls._extra_recoveries(slip, ctx, round_money(gross - deductions, currency)):
            amount = round_money(vals.get("amount", 0.0), currency)
            if amount <= 0:
                continue
            await PayslipLine.create(**{**vals, "payslip": slip.id, "component_type": "Deduction", "amount": amount})
            deductions += amount

        net = round_money(gross - deductions, currency)
        if net < 0:
            raise UserError(
                t(
                    "Payslip net pay is negative ({net}): deductions ({deductions}) "
                    "exceed gross ({gross}). Check the salary structure.",
                    net=net,
                    deductions=round_money(deductions, currency),
                    gross=round_money(gross, currency),
                )
            )
        # Compute is the one writer of these figures, and it has just checked the slip is
        # still open: a Computed slip is frozen against hand edits, not against Compute, so
        # the write runs past that freeze.
        with elevate():
            await cls.update(
                [slip], state="Computed",
                gross=round_money(gross, currency), total_deductions=round_money(deductions, currency),
                net=net, employer_cost=round_money(employer, currency),
                # 1 unit of payroll currency in the contract's: the inverse of the way in.
                pay_rate=1.0 / rate if rate else 1.0,
            )

    async def _extra_recoveries(cls, slip, ctx, available):
        """Deductions that take back money the company is owed, decided after the salary
        structure has run: a list of PayslipLine values (`code`, `name`, `amount` and any
        field the extending module adds), each amount in the payslip's currency.

        After the structure, because a recovery is bounded by what the period actually left
        to pay — `available`, the net so far — and a structure component cannot know that.
        Nor does it have to be added to every company's and every country's structure, which
        is where one that was forgotten would silently recover nothing. An extending module
        returns `await super()._extra_recoveries(...)` plus its own, never more in total than
        `available` less what the others took."""
        return []

    async def _gather_period_inputs(cls, slips):
        """Bring onto each open payslip what its employee's period holds — approved overtime
        here; an extending module adds its own (commission_payroll's commission input) and
        calls super(). Runs when a draft is saved with a new employee, contract or period, so
        the form shows them before Compute, and again at Compute. Re-run safe: what no longer
        falls in the period is let go."""
        for slip in slips:
            if slip.state in ("Draft", "Computed"):
                await cls._link_overtime(slip)

    async def _link_overtime(cls, slip):
        """Link the period's approved overtime to this payslip — the per-tier basis
        shown on the form, and the guard that stops a second payslip re-paying a claim —
        and release claims linked earlier that no longer belong to it (the period or the
        employee changed, the claim was withdrawn). Idempotent."""
        Overtime = get_model("Overtime")
        d_from, d_to = _as_date(slip.date_from), _as_date(slip.date_to)
        approved = await Overtime.filter(employee=slip.employee_id, state="Approved").all()
        to_link = [
            o for o in approved
            if d_from and d_to and (od := _as_date(o.date)) and d_from <= od <= d_to
            and o.payslip_id in (None, slip.id)
        ]
        keep = {o.id for o in to_link}
        stale = [o for o in await Overtime.filter(payslip=slip.id).all() if o.id not in keep]
        # Linking approved overtime to the payslip writes Overtime — payroll_user is
        # read-only there; trusted side-effect of the payslip's own period, so elevate.
        with elevate():
            if stale:
                await Overtime.update(stale, payslip=None)
            fresh = [o for o in to_link if o.payslip_id != slip.id]
            if fresh:
                await Overtime.update(fresh, payslip=slip.id)

    async def _component_amount(cls, comp, ctx, funcs, overrides, *, contract_rate):
        # The contract's per-employee override line for this component, if any. For a
        # Fixed component the line's amount is this employee's figure; a component with no
        # line (e.g. added to the structure after the contract was seeded, or a settlement
        # structure's) falls back to the structure default.
        #
        # Everything here is in the PAYROLL currency. The structure's own amounts — a Fixed
        # default, a Quantity × Rate rate, a bracket's bands, a number in a formula — are
        # written in it and used as they are. A contract line's figures are the contract's,
        # in its currency, so they go in at `contract_rate` (`Contract.payroll_rate`):
        # required, so no caller can read one without saying what it is worth here. A
        # percentage is a share, not money, and is never converted.
        ov = overrides.get(comp.id)
        # A per-employee rate override is optional and only applies when set to a non-zero
        # value (a seeded line carries rate 0, meaning "use the structure rate").
        if comp.amount_type == "Percentage":
            rate = ov.rate if (ov is not None and ov.rate) else comp.rate
            base = ctx.get(comp.base_code, ctx.get("wage", 0.0)) if comp.base_code else ctx.get("wage", 0.0)
            return (rate or 0.0) / 100.0 * (base or 0.0)
        if comp.amount_type == "Bracket":
            await comp.fetch_related("bracket_table")
            if not comp.bracket_table:
                return 0.0
            fn = funcs.get(comp.bracket_table.code)
            if not fn:
                raise UserError(t("Salary component '{name}' references a bracket table that is missing or inactive.", name=comp.name))
            base = ctx.get(comp.base_code, ctx.get("wage", 0.0)) if comp.base_code else ctx.get("wage", 0.0)
            return fn(base or 0.0)
        if comp.amount_type == "Quantity × Rate":
            qty = ctx.get(comp.quantity_code, 0.0) if comp.quantity_code else 0.0
            rate = ov.rate * contract_rate if (ov is not None and ov.rate) else comp.rate
            return (qty or 0.0) * (rate or 0.0)
        if comp.amount_type == "Code":
            if not comp.formula:
                return 0.0
            try:
                return float(safe_eval(comp.formula, dict(ctx), funcs))
            except FormulaError as e:
                raise UserError(t("Salary component '{name}' has an invalid formula: {error}", name=comp.name, error=e))
        # Fixed
        amount = ov.amount * contract_rate if ov is not None else comp.default_amount
        return amount or 0.0

    @Model.method
    async def action_compute(cls, records):
        for slip in records:
            await cls._compute_one(slip)

    @Model.method
    async def action_lock(cls, records):
        if any(slip.state == "Cancelled" for slip in records):
            raise UserError(t("A cancelled payslip can't be locked. Reset it to draft and compute it first."))
        for slip in records:
            await cls._reconcile_on_lock(slip)
        await cls.update(records, state="Locked")

    @Model.method
    async def action_cancel(cls, records):
        """Cancel locked payslips — the one way to change figures that have been finalised.

        Everything locking did is reversed: a leave encashment gives the days it consumed
        back to the balance (a reversing ledger entry; a ledger never forgets). What was
        PAID is not undone — that money really moved — so `amount_paid` stays on the slip,
        and is settled against the corrected payslip once it is locked again. The
        accounting bridge extends this to cancel the slip's journal entry.
        """
        for slip in records:
            if slip.state != "Locked":
                raise UserError(t("Only a locked payslip can be cancelled."))
        for slip in records:
            await cls._reverse_on_cancel(slip)
        await cls.update(records, state="Cancelled")

    @Model.method
    async def action_reset_to_draft(cls, records):
        """Reopen a payslip for correction: a cancelled one, or a computed one that has not
        been locked yet.

        A Computed slip is frozen against hand edits, so before this it could not take the
        one-off input its review turned up (a bonus, a commission) — Compute again recomputed
        the same figures, and the only way back was to lock it and cancel it. Nothing has
        been posted or paid from a Computed slip, so returning it to Draft costs nothing."""
        for slip in records:
            if slip.state not in ("Computed", "Cancelled"):
                raise UserError(t("Only a computed or cancelled payslip can be reset to draft."))
        await cls.update(records, state="Draft")

    async def delete(cls, records):
        """A payslip that was finalised or paid is the record behind a payment (and, with
        accounting, a ledger entry): it is cancelled, never deleted."""
        for slip in records:
            if slip.state == "Locked" or slip.amount_paid:
                raise UserError(t(
                    "A locked or paid payslip can't be deleted. Cancel it instead."
                ))
        return await super().delete(records)

    # ---- settlement ---------------------------------------------------------

    async def register_payment(cls, records, amount=None, when=None, reference=None):
        """Record that money has actually moved for these payslips.

        The single write path for settlement. The Mark Paid buttons, a salary-file
        generator (the UAE WPS file and its siblings) and the accounting bridge all come
        through here, so there is exactly one place that decides what "paid" means and
        exactly one seam for a module that needs to do more.

        `amount` settles a PART payment against one payslip; left blank, each slip is
        settled for whatever it still owes. A slip that owes nothing is skipped rather
        than refused — that is what makes re-issuing a salary file safe.

        Returns the `(payslip, amount_applied)` pairs it actually changed, so an extension
        knows what to book. An empty list means nothing was outstanding.
        """
        if amount is not None and len(records) != 1:
            raise UserError(t("A part payment can only be recorded against a single payslip."))
        settled = []
        for slip in records:
            if slip.state != "Locked":
                raise UserError(t("Lock the payslip before recording a payment against it."))
            await slip.fetch_related("currency")
            outstanding = round_money(slip.net - slip.amount_paid, slip.currency)
            if outstanding <= 0:
                continue
            applied = round_money(min(amount, outstanding), slip.currency) if amount is not None else outstanding
            if applied <= 0:
                continue
            await cls.update(
                [slip],
                amount_paid=round_money(slip.amount_paid + applied, slip.currency),
                payment_date=when or await company_today(slip.company_id),   # the employer's day
                payment_reference=reference or slip.payment_reference,
            )
            settled.append((slip, applied))
        advance_ids = [slip.id for slip, _applied in settled if slip.settlement_type == "Leave Advance"]
        if advance_ids:
            await cls._close_leave_advance_activities(
                await cls.filter(Q(id__in=advance_ids) & Q(payment_status="Paid")).all()
            )
        return settled

    @Model.method
    async def action_mark_paid(cls, records):
        """Mark the selected locked payslips paid in full.

        Reports what happened rather than succeeding in silence: at run scale the normal
        outcome is partial (some already paid, some not locked yet), and a button whose
        only outcomes are silence and an exception cannot say so.
        """
        payable = [s for s in records if s.state == "Locked"]
        not_locked = len(records) - len(payable)
        settled = await cls.register_payment(payable)
        already = len(payable) - len(settled)

        if not settled:
            return {
                "type": "notify",
                "color": "orange",
                "title": t("Nothing to pay"),
                "message": t("Every payslip you selected is either already paid or not locked yet."),
            }

        parts = [t_plural(
            "Marked {count} payslip paid.", "Marked {count} payslips paid.", count=len(settled),
        )]
        if already:
            parts.append(t_plural(
                "{count} was already paid.", "{count} were already paid.", count=already,
            ))
        if not_locked:
            parts.append(t_plural(
                "{count} is not locked yet.", "{count} are not locked yet.", count=not_locked,
            ))
        return {
            "type": "notify",
            "color": "green",
            "title": t("Payroll paid"),
            "message": " ".join(parts),
        }

    async def _reconcile_on_lock(cls, slip):
        """Locking a settlement posts its balance reconciliation. A Leave Encashment
        consumes the encashed days from the leave balance (a negative TimeOffLedger
        entry); idempotent via the payslip link so a re-lock never double-consumes.
        (A Leave Advance consumes nothing: the time off it pays for took its days off the
        balance when it was approved, and the advance itself is recovered on the payslips
        covering the leave — see _leave_advance_recoveries. Termination has no balance to
        consume.)"""
        if slip.settlement_type != "Leave Encashment":
            return
        await slip.fetch_related("time_off_type")
        if not slip.time_off_type or not slip.time_off_days:
            return
        # Idempotent on the NET of this slip's entries rather than on "any entry exists": a
        # cancelled encashment leaves a consumption and its reversal behind (net zero), and
        # locking it again must consume the days again.
        await cls._set_leave_consumption(slip, -abs(slip.time_off_days))

    async def _reverse_on_cancel(cls, slip):
        """Undo what locking did, and let go of what the payslip claimed: a cancelled payslip
        pays nothing, so it holds nothing. Encashed days go back to the balance; the period's
        overtime claims are released, so a payslip that redoes this one can pay them. If this
        one is reset and computed instead, it takes back whatever is still free. An extending
        module releases its own claims and calls super() (commission_payroll's commissions)."""
        if slip.settlement_type == "Leave Encashment":
            await cls._set_leave_consumption(slip, 0.0)
        Overtime = get_model("Overtime")
        held = await Overtime.filter(payslip=slip.id).all()
        if held:
            # payroll_user is read-only on Overtime; releasing the link is part of cancelling.
            with elevate():
                await Overtime.update(held, payslip=None)

    async def _set_leave_consumption(cls, slip, target):
        """Post whatever brings this slip's net leave-ledger movement to `target`.

        The ledger is append-only in spirit — a reversal is a new opposite entry, never a
        deletion — so the balance history keeps both the consumption and its undoing, each
        linked to the payslip that caused it."""
        TimeOffLedger = get_model("TimeOffLedger")
        entries = await TimeOffLedger.filter(payslip=slip.id).all()
        current = round(sum(e.quantity for e in entries), 2)
        delta = round(target - current, 2)
        if not delta:
            return
        type_id = slip.time_off_type_id or (entries[0].time_off_type_id if entries else None)
        if not type_id:
            return
        # Reconciling leave writes the TimeOffLedger — payroll_user is read-only there; a
        # trusted side-effect of locking/cancelling the payslip, so elevate.
        with elevate():
            await TimeOffLedger.create(
                employee=slip.employee_id, time_off_type=type_id,
                date=slip.date_to, quantity=delta,
                source="Adjustment", payslip=slip.id, company=slip.company_id,
            )


class PayslipLine(Model):
    """One computed component on a payslip."""

    _verbose_name = "Payslip Line"
    _order_by = ["id ASC"]
    # A line of a locked payslip is part of what was posted and paid — frozen with it, so
    # the figures can't be changed one line at a time through the API either. Keyed on a
    # local mirror of the payslip's state so it evaluates on the line's own data.
    _controlled_edits = [{"exclusions": [], "condition": "Q(payslip_state__in=['Locked', 'Cancelled'])"}]

    payslip = ManyToOne("Payslip", related_name="lines", required=True, on_delete="CASCADE", description="Payslip")
    payslip_state = Selection(
        choices=["Draft", "Computed", "Locked", "Cancelled"],
        related_field="payslip__state",
        description="Payslip Status",
    )
    code = Char(max_length=64, description="Code")
    name = Char(max_length=255, description="Component")
    component_type = Selection(
        choices=["Base", "Allowance", "Deduction", "Employer Contribution"],
        default="Allowance",
        description="Type",
    )
    # Mirror the parent payslip's currency onto each line (non-stored) so the amount
    # renders with a currency symbol in the embedded lines list.
    currency = ManyToOne(
        "Currency",
        related_name="payslip_lines_currency",
        description="Currency",
        related_field="payslip__currency",
        store=False,
        on_delete="SET NULL",
    )
    amount = Monetary(default=0.0, description="Amount", currency_field="currency")
    # The account role a deduction is credited to instead of Deductions Payable, when it is
    # not owed to anyone else but settles money the employee owes the company (an employee
    # advance → `employee_advances`). Read by the accounting bridge; blank for an ordinary
    # deduction. Set by the module that writes the line, never typed.
    settles_account_role = Char(max_length=64, readonly=True, description="Settles Account Role")
    # Set on the line that takes back (or hands back) a leave salary advance: which advance
    # it settles. What the employee still owes on an advance is read from these lines.
    leave_advance = ManyToOne(
        "Payslip",
        related_name="recovery_lines",
        on_delete="RESTRICT",
        description="Leave Advance",
    )


class PayslipInput(Model):
    """A one-off amount on a single payslip — a bonus, a commission, a correction — of a
    declared Payslip Input Type. Its code (the type's) is what a salary-component formula
    reads; a payslip without one reads 0 for it."""

    _verbose_name = "Payslip Input"
    _order_by = ["sequence ASC", "id ASC"]
    # An input feeds the figures; once the payslip is locked those figures are final.
    _controlled_edits = [{"exclusions": [], "condition": "Q(payslip_state__in=['Locked', 'Cancelled'])"}]

    payslip = ManyToOne("Payslip", related_name="inputs", required=True, on_delete="CASCADE", description="Payslip")
    payslip_state = Selection(
        choices=["Draft", "Computed", "Locked", "Cancelled"],
        related_field="payslip__state",
        description="Payslip Status",
    )
    input_type = ManyToOne(
        "PayslipInputType",
        related_name="inputs",
        on_delete="RESTRICT",
        description="Input",
    )
    name = Char(max_length=255, description="Description")
    # DERIVED from the input type — the code its formulas read. A caller may still name an
    # input by code alone (an integration upserting `commission`); it is resolved to the
    # declared type, and refused when no type declares it.
    code = Char(max_length=64, required=True, readonly=True, description="Code")
    amount = Monetary(default=0.0, description="Amount", currency_field="currency")
    currency = ManyToOne(
        "Currency",
        related_name="payslip_inputs_currency",
        description="Currency",
        related_field="payslip__currency",
        store=False,
        on_delete="SET NULL",
    )
    sequence = Integer(default=10, description="Sequence")

    async def create(cls, records):
        for record in records:
            input_type = await cls._resolve_input_type(record.get("input_type"), record.get("code"))
            record["input_type"] = input_type.id
            record["code"] = input_type.code          # DERIVED: the type decides the code
            if not record.get("name"):
                record["name"] = input_type.name
        return await super().create(records)

    async def update(cls, records, **vals):
        if "input_type" in vals or "code" in vals:
            input_type = await cls._resolve_input_type(vals.get("input_type"), vals.get("code"))
            vals["input_type"] = input_type.id
            vals["code"] = input_type.code
        return await super().update(records, **vals)

    async def _resolve_input_type(cls, input_type, code):
        InputType = get_model("PayslipInputType")
        if input_type:
            type_id = input_type if isinstance(input_type, int) else input_type.id
            found = await InputType.filter(id=type_id).first()
        elif code:
            found = await InputType.filter(code=code).first()
            if not found:
                raise ValidationError(t(
                    "There is no payslip input type with the code '{code}'. Add it under "
                    "Payroll Setup, in Payslip Input Types, first.",
                    code=code,
                ))
        else:
            found = None
        if not found:
            raise ValidationError(t("Choose the input this amount is for."))
        return found
