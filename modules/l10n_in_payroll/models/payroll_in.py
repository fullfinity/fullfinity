# SPDX-License-Identifier: Apache-2.0
import base64
import calendar
from datetime import date

from fullfinity.engine.base import *

from . import _india


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


class EmployeeIndia(Model):
    """What India's payroll rules and returns need to know about an employee."""

    __inherit__ = "Employee"

    in_uan = Char(max_length=12, description="UAN", groups=["hr_manager"],
                  hint="The 12-digit Universal Account Number EPFO gave the employee.")
    in_pan = Char(max_length=10, description="PAN", groups=["hr_manager"], hint="Permanent Account Number.")
    in_esi_number = Char(max_length=10, description="ESI Number", groups=["hr_manager"],
                         hint="The 10-digit insurance number ESIC gave the employee.")
    in_old_tax_regime = Boolean(default=False, description="Old Tax Regime", groups=["hr_manager"],
                                hint="The employee opted out of the new tax regime, which is otherwise the default.")
    in_eps_member = Boolean(default=True, description="EPS Member", groups=["hr_manager"],
                            hint="A member of the Employees' Pension Scheme. Off for someone who joined EPF above the "
                            "ceiling and never was one — the employer's whole 12% then goes to EPF.")
    in_pf_full_wages = Boolean(default=False, description="PF on Full Wages", groups=["hr_manager"],
                               hint="Employee and employer contribute to EPF on the whole PF wages rather than on "
                               "the wage ceiling. EPS stays within the ceiling.")


class SalaryComponentIndia(Model):
    """How a component counts for India's rules."""

    __inherit__ = "SalaryComponent"

    in_pf_wage = Boolean(default=False, description="EPF Wages",
                         hint="Basic pay, dearness allowance or retaining allowance — the wages EPF is charged on "
                         "(Code on Social Security s. 2(88)). Other allowances count only above half of the pay.")
    in_one_off = Boolean(default=False, description="One-off Pay",
                         hint="Paid once, like a bonus: taxed in the month paid, not projected over the year, and "
                         "outside the wages PF and ESI are charged on.")


class PayrollYearOpeningIndia(Model):
    """The tax year so far, for a company starting mid-year or a new joiner: what a previous
    employer or system paid and deducted (for a joiner, the figures declared on joining).
    Same names as the payslip's, so the year's total is one sum (`Payslip._year_to_date`)."""

    __inherit__ = "PayrollYearOpening"

    in_taxable_salary = Monetary(currency_field="currency", description="Taxable Salary",
                                 hint="Salary taxed in the tax year up to the As Of date, before deductions.")
    in_tds = Monetary(currency_field="currency", description="Income Tax Deducted",
                      hint="Income tax deducted at source in the tax year up to the As Of date.")
    in_professional_tax = Monetary(currency_field="currency", description="Professional Tax",
                                   hint="Professional tax paid in the tax year up to the As Of date. "
                                   "Deducted from taxable salary under the old tax regime.")


class PayslipIndia(Model):
    """India's statutory deductions as formula functions, and the figures each payslip keeps
    so the rest of the tax year — and the PF return — can read them."""

    __inherit__ = "Payslip"

    in_taxable_salary = Monetary(currency_field="currency", readonly=True, description="Taxable Salary",
                                 hint="Salary taxed this month.")
    in_tds = Monetary(currency_field="currency", readonly=True, description="Income Tax Deducted")
    in_professional_tax = Monetary(currency_field="currency", readonly=True, description="Professional Tax")
    in_pt_not_calculated = Boolean(readonly=True, description="Professional Tax Not Calculated",
                                   hint="The company's state has no professional-tax schedule in this package.")
    in_epf_wages = Monetary(currency_field="currency", readonly=True, description="EPF Wages")
    in_eps_wages = Monetary(currency_field="currency", readonly=True, description="EPS Wages")
    in_edli_wages = Monetary(currency_field="currency", readonly=True, description="EDLI Wages")

    def _payslip_function_docs(cls):
        names = {
            "in_pf_employee": "The employee's EPF contribution", "in_pf_eps": "The employer's EPS contribution",
            "in_pf_employer": "The employer's EPF contribution", "in_pf_edli": "EDLI contribution",
            "in_pf_admin": "EPF administration charges", "in_esi_employee": "The employee's ESI contribution",
            "in_esi_employer": "The employer's ESI contribution", "in_professional_tax": "The month's professional tax",
            "in_tds": "Income tax to deduct this month",
            "in_gratuity": "Gratuity due on leaving",
        }
        return super()._payslip_function_docs() + [(f"{name}()", name, t(doc)) for name, doc in names.items()]

    async def _india_basis(cls, contract, d_from, slip):
        """The structure's component flags, the company's state, and what the tax year so
        far taxed and deducted (`Payslip._year_to_date`: earlier payslips, and a year-to-date
        opening for pay before them)."""
        await contract.fetch_related("employee", "company", "company__state")
        structure_id = (slip.salary_structure_id if slip is not None and slip.salary_structure_id else None) \
            or contract.salary_structure_id
        components = {}
        if structure_id:
            for component in await get_model("SalaryComponent").filter(structure=structure_id).all():
                if component.code:
                    components[component.code] = component
        year = {"taxable": 0.0, "tds": 0.0, "pt": 0.0}
        if contract.employee_id:
            year = await get_model("Payslip")._year_to_date(
                contract.employee_id, _india.tax_year_start(d_from), d_from,
                {"taxable": "in_taxable_salary", "tds": "in_tds", "pt": "in_professional_tax"},
            )
        return components, year

    def _india_for_month(cls, contract, d_from, d_to, amounts, components, year):
        """Every statutory figure for one employee and month, from the month's amounts."""
        employee, company = contract.employee, contract.company
        earnings = {code: amounts.get(code, 0.0) for code, c in components.items()
                    if c.component_type in ("Base", "Allowance")}
        one_off = sum(v for code, v in earnings.items() if components[code].in_one_off)
        recurring = sum(v for code, v in earnings.items() if not components[code].in_one_off)
        unpaid = amounts.get("unpaid_days", 0.0)
        ratio = (recurring - unpaid) / recurring if recurring else 1.0
        statutory = sum(v for code, v in earnings.items()
                        if components[code].in_pf_wage and not components[code].in_one_off)
        wages_paid = recurring - unpaid
        pf_wages = _india.pf_wages(statutory * ratio, (recurring - statutory) * ratio)
        pf = _india.pf(pf_wages, _india.pf_ceiling(d_from, d_to),
                       eps_member=employee.in_eps_member, full_wages=employee.in_pf_full_wages)
        esi_employee, esi_employer = _india.esi(wages_paid, recurring, calendar.monthrange(d_to.year, d_to.month)[1])
        state_code = company.state.code if company and company.state else None
        pt = _india.professional_tax(state_code, wages_paid + one_off, d_to, woman=employee.gender == "Female")
        pt_full = _india.professional_tax(state_code, recurring, d_to, woman=employee.gender == "Female") or 0.0

        # Income tax (s. 392): the year's salary estimated — what was taxed already, this
        # month, and this month's regular pay for the months still to come — taxed at the
        # year's rates, and what remains of it spread over the remaining months.
        new_regime = not employee.in_old_tax_regime
        start = _india.tax_year_start(d_from)
        year_end = date(start.year + 1, 3, 31)
        end = contract.date_end if contract.date_end and start <= contract.date_end <= year_end else year_end
        remaining = max(1, (end.year - d_from.year) * 12 + end.month - d_from.month + 1)
        taxable = wages_paid + one_off
        projected = year["taxable"] + taxable + recurring * (remaining - 1)
        deductions = _india.standard_deduction(new_regime)
        if not new_regime:                                  # professional tax: old regime only
            deductions += year["pt"] + (pt or 0.0) + pt_full * (remaining - 1)
        age = _india.age_group(employee.date_of_birth, start) if employee.date_of_birth else "below 60"
        tax = _india.annual_tax(projected - deductions, new_regime=new_regime, age_group=age)
        tds = max(0.0, _india.round_half_up((tax - year["tds"]) / remaining))
        return {"pf": pf, "esi": (esi_employee, esi_employer), "pt": pt, "tds": tds, "taxable": taxable}

    async def _payslip_functions(cls, contract, ctx, d_from, d_to, slip):
        functions = await super()._payslip_functions(contract, ctx, d_from, d_to, slip)
        components, year = await cls._india_basis(contract, d_from, slip)
        state = {}

        def figures():
            if not state:
                state.update(cls._india_for_month(contract, d_from, d_to, ctx, components, year))
            return state

        # Gratuity: 15 days' wages (basic + DA, a day being a month's wages / 26) for every
        # completed year of service, a part over six months counting as a year, once five
        # years are served, at most Rs 20 lakh.
        pay_codes = []
        if contract.salary_structure_id:
            pay_codes = [c.code for c in await get_model("SalaryComponent").filter(
                structure=contract.salary_structure_id, in_pf_wage=True).all() if c.code]

        def gratuity():
            years_served = ctx.get("service_days", 0.0) / 365
            whole = int(years_served)
            years = whole + (1 if years_served - whole > 0.5 else 0)
            if years_served < 5:
                return 0.0
            wages = sum(ctx.get(code, 0.0) for code in pay_codes)
            return round(min(15 * wages / 26 * years, 2000000.0), 2)

        functions.update({
            "in_gratuity": gratuity,
            "in_pf_employee": lambda: figures()["pf"]["employee"],
            "in_pf_eps": lambda: figures()["pf"]["eps"],
            "in_pf_employer": lambda: figures()["pf"]["employer"],
            "in_pf_edli": lambda: figures()["pf"]["edli"],
            "in_pf_admin": lambda: figures()["pf"]["admin"],
            "in_esi_employee": lambda: figures()["esi"][0],
            "in_esi_employer": lambda: figures()["esi"][1],
            "in_professional_tax": lambda: figures()["pt"] or 0.0,
            "in_tds": lambda: figures()["tds"],
        })
        return functions

    async def _compute_one(cls, slip):
        """Keep the month's taxed salary, tax, professional tax and PF wages — the rest of the
        tax year projects from them, and the PF return reports them. Worked out from the
        payslip's own lines with the same function its formulas called."""
        await super()._compute_one(slip)
        slip = await cls.filter(id=slip.id).prefetch_related("lines", "contract").first()
        if slip.contract is None:
            return
        d_from, d_to = _as_date(slip.date_from), _as_date(slip.date_to)
        components, year = await cls._india_basis(slip.contract, d_from, slip)
        amounts = {line.code: line.amount for line in (slip.lines or [])}
        figures = cls._india_for_month(slip.contract, d_from, d_to, amounts, components, year)
        with elevate():
            await cls.update(
                [slip], in_taxable_salary=figures["taxable"], in_tds=amounts.get("tds", 0.0),
                in_professional_tax=figures["pt"] or 0.0, in_pt_not_calculated=figures["pt"] is None,
                in_epf_wages=figures["pf"]["epf_wages"], in_eps_wages=figures["pf"]["eps_wages"],
                in_edli_wages=figures["pf"]["edli_wages"],
            )


class PayslipRunIndia(Model):
    """The EPF Electronic Challan-cum-Return (ECR) for a locked batch: one line per member,
    the eleven ECR fields separated by #~#, in whole rupees (EPFO's ECR 2.0 file structure)."""

    __inherit__ = "PayslipRun"

    async def _ecr_lines(cls, slips):
        lines, missing = [], []
        for slip in slips:
            await slip.fetch_related("employee", "lines")
            employee = slip.employee
            uan = (employee.in_uan or "").strip() if employee else ""
            if not (uan.isdigit() and len(uan) == 12):
                missing.append(employee.name if employee else str(slip.id))
                continue
            amounts = {line.code: line.amount for line in (slip.lines or [])}
            ncp = max(0, round(slip.working_days - slip.paid_days))
            fields = [uan, employee.name, round(slip.gross), round(slip.in_epf_wages), round(slip.in_eps_wages),
                      round(slip.in_edli_wages), round(amounts.get("pf_employee", 0.0)),
                      round(amounts.get("eps", 0.0)), round(amounts.get("pf_employer", 0.0)), ncp, 0]
            lines.append("#~#".join(str(f) for f in fields))
        if missing:
            raise UserError(t_plural(
                "{names} has no 12-digit UAN. Add it on the employee and try again.",
                "{names} have no 12-digit UAN. Add it on the employees and try again.",
                count=len(missing), names=summarize_list(missing, limit=3, separator=", "),
            ))
        return lines

    @Model.method
    async def action_ecr_file(cls, records):
        Payslip = get_model("Payslip")
        run = records[0]
        slips = await Payslip.filter(run=run.id, state="Locked").all()
        if not slips:
            raise UserError(t("Lock the payslips before generating the ECR file."))
        content = "\r\n".join(await cls._ecr_lines(slips)) + "\r\n"
        return {
            "type": "file_download",
            "filename": f"ECR_{run.name or run.id}.txt",
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "mimetype": "text/plain",
        }
