# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *

from . import _cpf


class EmployeeSingapore(Model):
    """What CPF and the self-help groups need to know about an employee."""

    __inherit__ = "Employee"

    sg_pr_date = Date(
        description="Singapore PR Since",
        hint="The day the employee became a Singapore Permanent Resident. A PR's CPF rates are "
        "graduated in the first two years. Leave blank for a citizen or a foreigner.",
        groups=["hr_manager"],
    )
    sg_pr_rates = Selection(
        choices=["Graduated (G/G)", "Full Employer, Graduated Employee (F/G)", "Full (F/F)"],
        default="Graduated (G/G)",
        description="PR Contribution Rates",
        hint="Which CPF rates a 1st or 2nd-year PR contributes at — graduated unless the employer "
        "and employee jointly applied to CPF for higher rates.",
        groups=["hr_manager"],
    )
    sg_shg_fund = Selection(
        choices=["CDAC", "ECF", "MBMF", "SINDA"],
        description="Self-Help Group Fund",
        hint="CDAC for Chinese, ECF for Eurasian, SINDA for Indian employees (citizens and PRs; "
        "SINDA also EP holders); MBMF for every Muslim employee. Blank when none applies or the "
        "employee opted out.",
        groups=["hr_manager"],
    )


class SalaryComponentSingapore(Model):
    """Which CPF wage class a component's amount is: CPF is charged on Ordinary Wages
    (paid for the month, capped monthly) and Additional Wages (bonuses and other
    non-monthly pay, capped by the yearly ceiling). A deduction in a class reduces it —
    unpaid days are Ordinary Wage not paid."""

    __inherit__ = "SalaryComponent"

    cpf_wage_class = Selection(
        choices=["Ordinary Wage", "Additional Wage"],
        description="CPF Wages",
        hint="Whether this amount is an Ordinary or an Additional Wage for CPF. Leave blank for "
        "anything that is not wages (CPF itself, a reimbursement).",
    )


class PayrollYearOpeningSingapore(Model):
    """The calendar year so far, for a company starting mid-year: the wages earlier payroll
    subjected to CPF, which the yearly Additional Wage ceiling is measured against. Same
    names as the payslip's, so the year's total is one sum (`Payslip._year_to_date`)."""

    __inherit__ = "PayrollYearOpening"

    cpf_ordinary_wages = Monetary(currency_field="currency", description="CPF Ordinary Wages",
                                  hint="Ordinary Wages subject to CPF this year up to the As Of date.")
    cpf_additional_wages = Monetary(currency_field="currency", description="CPF Additional Wages",
                                    hint="Additional Wages subject to CPF this year up to the As Of date.")
    cpf_additional_paid = Monetary(currency_field="currency", description="Additional Wages Paid",
                                   hint="All Additional Wages paid this year up to the As Of date, "
                                   "including any above the ceiling.")


class PayslipSingapore(Model):
    """CPF, SDL and the self-help group contribution as functions the Singapore structure's
    formulas call, and the wages each payslip subjected to CPF, kept so that later months
    in the year can apply the yearly Additional Wage ceiling exactly."""

    __inherit__ = "Payslip"

    cpf_ordinary_wages = Monetary(currency_field="currency", readonly=True, description="CPF Ordinary Wages",
                                  hint="Ordinary Wages subject to CPF this month, within the monthly ceiling.")
    cpf_additional_wages = Monetary(currency_field="currency", readonly=True, description="CPF Additional Wages",
                                    hint="Additional Wages subject to CPF this month, within the yearly ceiling.")
    cpf_additional_paid = Monetary(currency_field="currency", readonly=True, description="Additional Wages Paid",
                                   hint="All Additional Wages paid this month, before the ceiling.")

    def _payslip_function_docs(cls):
        return super()._payslip_function_docs() + [
            ("sg_cpf_total()", "sg_cpf_total", t("CPF contribution for the month, employer and employee together")),
            ("sg_cpf_employee()", "sg_cpf_employee", t("The employee's share of the month's CPF")),
            ("sg_sdl()", "sg_sdl", t("Skills Development Levy for the month")),
            ("sg_shg()", "sg_shg", t("The month's contribution to the employee's self-help group fund")),
        ]

    async def _cpf_basis(cls, contract, d_from, slip):
        """What CPF for a month needs besides its wages: which of the structure's codes are
        CPF wages (and in which class), and what the calendar year so far subjected to
        CPF (`Payslip._year_to_date`: earlier payslips, and a year-to-date opening for pay
        before them)."""
        await contract.fetch_related("employee", "employee__nationality")
        structure_id = (slip.salary_structure_id if slip is not None and slip.salary_structure_id else None) \
            or contract.salary_structure_id
        classes = {}
        if structure_id:
            for component in await get_model("SalaryComponent").filter(structure=structure_id).all():
                if component.code and component.cpf_wage_class:
                    sign = -1.0 if component.component_type == "Deduction" else 1.0
                    classes[component.code] = (component.cpf_wage_class, sign)
        year = {"ow": 0.0, "aw": 0.0, "aw_paid": 0.0}
        if contract.employee_id:
            year = await get_model("Payslip")._year_to_date(
                contract.employee_id, d_from.replace(month=1, day=1), d_from,
                {"ow": "cpf_ordinary_wages", "aw": "cpf_additional_wages", "aw_paid": "cpf_additional_paid"},
            )
        return classes, year

    def _cpf_from_amounts(cls, contract, d_from, d_to, amounts, classes, year):
        def wages(wage_class):
            return max(0.0, sum(sign * amounts.get(code, 0.0)
                                for code, (cls_, sign) in classes.items() if cls_ == wage_class))
        return cls._cpf_for_month(contract.employee, contract, d_from, d_to,
                                  wages("Ordinary Wage"), wages("Additional Wage"),
                                  year["ow"], year["aw"], year["aw_paid"])

    async def _payslip_functions(cls, contract, ctx, d_from, d_to, slip):
        functions = await super()._payslip_functions(contract, ctx, d_from, d_to, slip)
        classes, year = await cls._cpf_basis(contract, d_from, slip)
        state = {}

        def compute():
            # Called by a component after the wage components have filled `ctx`.
            if not state:
                state.update(cls._cpf_from_amounts(contract, d_from, d_to, ctx, classes, year))
            return state

        functions.update({
            "sg_cpf_total": lambda: compute()["total"],
            "sg_cpf_employee": lambda: compute()["employee"],
            "sg_sdl": lambda: compute()["sdl"],
            "sg_shg": lambda: compute()["shg"],
        })
        return functions

    def _cpf_for_month(cls, employee, contract, d_from, d_to, ow, aw, year_ow, year_aw, year_aw_paid):
        """CPF for one employee and month, per CPF Board's rules (see `_cpf`)."""
        total_wages = ow + aw
        result = {"total": 0.0, "employee": 0.0, "sdl": _cpf.sdl(total_wages),
                  "shg": _cpf.shg(employee.sg_shg_fund if employee else None, total_wages),
                  "ow": 0.0, "aw": 0.0, "aw_paid": aw}
        if employee is None:
            return result
        citizen = bool(employee.nationality and employee.nationality.code == "SGP")
        pr = None
        if not citizen:
            if not employee.sg_pr_date or employee.sg_pr_date > d_to:
                return result                                   # a foreigner: no CPF
            pr = _cpf.pr_year(employee.sg_pr_date, d_from)
        if not employee.date_of_birth:
            raise UserError(t("{name} has no date of birth, which decides the CPF rates. Add it on the employee.",
                              name=employee.name))
        scheme = {"Graduated (G/G)": "G/G", "Full Employer, Graduated Employee (F/G)": "F/G",
                  "Full (F/F)": "F/F"}[employee.sg_pr_rates or "Graduated (G/G)"]
        row = _cpf.rates(_cpf.age_band(employee.date_of_birth, d_from), d_from, pr=pr, scheme=scheme)
        ow_subject = min(ow, _cpf.ow_ceiling(d_from))
        # The yearly Additional Wage ceiling: $102,000 less the year's Ordinary Wages subject
        # to CPF — estimated at each AW payment from this month's OW for the rest of the year
        # (to the contract's end when it ends this year), recalculated on the actual OW in
        # December or the last month of employment, when any shortfall or excess settles.
        end = contract.date_end if contract.date_end and contract.date_end.year == d_from.year else date(d_from.year, 12, 31)
        last_month = (d_to.year, d_to.month) == (end.year, end.month)
        remaining = (end.year - d_from.year) * 12 + end.month - d_from.month + 1
        if last_month:
            ceiling = max(0.0, _cpf.ANNUAL_CEILING - (year_ow + ow_subject))
            aw_subject = min(year_aw_paid + aw, ceiling) - year_aw
        else:
            ceiling = max(0.0, _cpf.ANNUAL_CEILING - (year_ow + ow_subject * remaining))
            aw_subject = max(0.0, min(aw, ceiling - year_aw))
        total, employee_share = _cpf.contribution(total_wages, ow_subject + aw_subject, row)
        result.update(total=total, employee=employee_share, ow=ow_subject, aw=aw_subject)
        return result

    async def _compute_one(cls, slip):
        """Keep what the payslip subjected to CPF — the next months of the year read it to
        apply the yearly Additional Wage ceiling. Worked out from the payslip's own lines
        with the same function its formulas called."""
        await super()._compute_one(slip)
        slip = await cls.filter(id=slip.id).prefetch_related("lines", "contract").first()
        if slip.contract is None:
            return
        d_from = slip.date_from if isinstance(slip.date_from, date) else date.fromisoformat(slip.date_from)
        d_to = slip.date_to if isinstance(slip.date_to, date) else date.fromisoformat(slip.date_to)
        classes, year = await cls._cpf_basis(slip.contract, d_from, slip)
        amounts = {line.code: line.amount for line in (slip.lines or [])}
        cpf = cls._cpf_from_amounts(slip.contract, d_from, d_to, amounts, classes, year)
        with elevate():
            await cls.update([slip], cpf_ordinary_wages=cpf["ow"], cpf_additional_wages=cpf["aw"],
                             cpf_additional_paid=cpf["aw_paid"])
