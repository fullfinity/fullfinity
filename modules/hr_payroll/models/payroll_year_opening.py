# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


def _to_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


class PayrollYearOpening(Model):
    """What an employee had already been paid, taxed and charged in the year BEFORE their
    first payslip here — the year-to-date figures a company brings when it starts on
    Fullfinity mid-year, or a new joiner brings from a previous employer.

    Rules that depend on the year so far (income tax projected over the year, a yearly
    contribution ceiling) read it through `Payslip._year_to_date`, the one place that adds
    it to the year's payslips. It is a checkpoint: it states the year to date at the END of
    its date, so payslips that start on or before that day are already in it and only later
    ones add to it.

    This model holds no figures of its own. Each country's payroll package adds the ones its
    rules read, under the SAME names as the payslip fields they stand for, so the year's
    total is one sum over both."""

    _verbose_name = "Year-to-Date Opening"
    _order_by = ["date DESC", "id DESC"]
    _name_field = "employee"

    employee = ManyToOne(
        "Employee",
        related_name="payroll_year_openings",
        required=True,
        on_delete="CASCADE",
        description="Employee",
        searchable=True,
    )
    date = Date(
        required=True,
        description="As Of",
        hint="The last day these figures cover. Payslips starting after it add to them; "
        "payslips of the year up to it are replaced by them.",
    )
    company = ManyToOne(
        "Company",
        related_name="payroll_year_openings",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        # Follows the employee, like every HR document.
        calculate="compute_company",
        store=True,
        readonly=False,
        description="Company",
        required=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="payroll_year_openings",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
        # The payroll currency, the one the payslips these figures join are worked out in.
        calculate="compute_currency",
        store=True,
        readonly=False,
    )

    @Model.calculate("employee")
    async def compute_company(self):
        """The employee's company — see `Employee.assign_document_company`."""
        await get_model("Employee").assign_document_company(self)

    @Model.calculate("company")
    async def compute_currency(self):
        """The company's payroll currency, as on a payslip."""
        Configuration = get_model("Configuration")
        company_ids = sorted({record.company_id for record in self if record.company_id})
        by_company = {cid: await Configuration.get_config("payroll_currency", cid) for cid in company_ids}
        currency_ids = [cid for cid in by_company.values() if cid]
        currencies = {c.id: c for c in await get_model("Currency").filter(id__in=currency_ids).all()} \
            if currency_ids else {}
        for record in self:
            currency = currencies.get(by_company.get(record.company_id))
            if currency is not None:
                record.currency = currency

    @Model.validate("date", "employee")
    async def _check_one_per_day(self):
        """Two openings for one employee on one day would leave the year to date depending
        on which was saved last — refused, so a correction edits the one that exists."""
        Opening = get_model("PayrollYearOpening")
        for record in self:
            with elevate():   # a clash is a clash whoever can see the other record
                clash = await Opening.filter(
                    Q(employee=record.employee_id), Q(date=record.date), ~Q(id=record.id),
                ).first()
            if clash:
                raise ValidationError(t(
                    "This employee already has a year-to-date opening on this date. "
                    "Change that one instead, or date this one differently."
                ))
