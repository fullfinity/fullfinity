# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float, round_money
from datetime import date


async def _rate_for(company_id, currency_id, on_date, required=True):
    """1 unit of `currency_id` = X units of the company's currency, on `on_date`.

    The company's own currency is 1.0 without a lookup; a foreign one needs a rate on file
    (CurrencyRate raises naming the missing rate when `required`)."""
    if not (company_id and currency_id):
        return None
    return await get_model("CurrencyRate").get_rate(
        currency_id, company_id, on_date or date.today(), required=required
    )


def _as_id(value):
    """A create/write relational value (an id or a record) as an id."""
    if value is None or isinstance(value, str):
        return None
    return value if isinstance(value, int) else value.id


class Expense(Model):
    """A single expense line on a report. `amount` is the net (pre-tax) value; an
    optional `tax` adds recoverable input tax, computed via the invoicing Tax engine."""

    _verbose_name = "Expense"
    _name_field = "description"
    _order_by = ["date DESC", "id DESC"]

    # A line is frozen whenever its report is out of Draft. The parent's own
    # controlled-edits freezes the `expense_lines` field (so add/remove/edit via the
    # report form is blocked); this covers a direct line write, so an approved report's
    # figures can't be altered line-by-line through the API either. The condition keys on
    # a local mirror of the report's state (`report_state`) rather than traversing the
    # relation, so it evaluates against the line's own loaded data.
    _controlled_edits = [{
        "exclusions": [],
        "condition": "Q(report_state__nin=['Draft'])",
    }]

    report = ManyToOne(
        "ExpenseReport",
        related_name="expense_lines",
        required=True,
        on_delete="CASCADE",
        description="Report",
    )
    # Local mirror of the parent report's state so the controlled-edits condition
    # evaluates against the line's own data (no relation traversal at write time).
    report_state = Selection(
        choices=["Draft", "Submitted", "Approved", "Posted", "Reimbursed", "Cancelled"],
        related_field="report__state",
        description="Report Status",
    )
    description = Char(max_length=255, required=True, description="Description")
    category = ManyToOne(
        "ExpenseCategory",
        related_name="expenses",
        required=True,
        on_delete="RESTRICT",
        description="Category",
    )
    date = Date(default=lambda self: date.today(), description="Date")
    amount = Monetary(default=0.0, currency_field="currency", description="Amount (net)")
    tax = ManyToOne(
        "Tax", related_name="expenses", on_delete="SET NULL", description="Tax",
        # An expense is something the company bought, so it carries purchase tax —
        # a sales tax here would be reclaimed on the wrong side.
        filter="Q(applies_on__in=['Purchase', 'Both'])",
    )
    tax_amount = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_tax_amount",
        description="Tax",
    )
    total = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_total",
        description="Total",
    )
    payment_mode = Selection(
        choices=["Employee (to reimburse)", "Company"],
        default="Employee (to reimburse)",
        description="Paid By",
        hint="Employee = the company reimburses them; Company = paid on a company account.",
    )
    # A company-paid expense never becomes a debt to the employee: it is settled by the
    # card or account it was charged to, so posting credits THAT account (a credit card's
    # liability, or the bank's in-transit leg) instead of the employee payable. Blank
    # resolves to the Company-Paid Expenses setting, then the company's first Bank/Cash
    # journal — the same override-then-resolve chain as every other journal setting.
    payment_journal = ManyToOne(
        "Journal",
        related_name="company_paid_expenses",
        on_delete="RESTRICT",
        description="Paid From",
        hint="The company card or bank account this was charged to. Leave blank to use the "
        "Company-Paid Expenses journal from Setup.",
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    receipt = File(description="Receipt")
    currency = ManyToOne(
        "Currency",
        related_name="expenses",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_currency(),
        description="Currency",
    )
    # The rate on the day the money was spent: 1 unit of the expense's currency = X units
    # of the company's. Resolved from the expense date whenever the currency or the date
    # changes while the report is still a draft, and frozen with it afterwards — so the
    # figure an approver signs off is the figure that posts. An expense in the company's own
    # currency carries 1.0 without a lookup.
    exchange_rate = Float(
        default=1.0,
        precision=10,
        readonly=True,
        description="Exchange Rate",
        hint="Rate on the expense date: 1 unit of the expense currency = X units of the "
        "company currency.",
    )
    company_currency = ManyToOne(
        "Currency",
        related_name="expenses_company_currency",
        on_delete="SET NULL",
        related_field="company__currency",
        store=False,
        description="Company Currency",
    )
    # The line in the company's currency, converted part by part (net, then tax) exactly as
    # posting converts it — so the report total, the payable and the entry agree to the cent.
    amount_company_currency = Monetary(
        default=0.0,
        currency_field="company_currency",
        store=True,
        calculate="compute_company_amounts",
        description="Amount (Company Currency)",
    )
    tax_company_currency = Monetary(
        default=0.0,
        currency_field="company_currency",
        store=True,
        calculate="compute_company_amounts",
        description="Tax (Company Currency)",
    )
    total_company_currency = Monetary(
        default=0.0,
        currency_field="company_currency",
        store=True,
        calculate="compute_company_amounts",
        description="Total (Company Currency)",
    )
    company = ManyToOne(
        "Company",
        related_name="expenses",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )

    async def create(cls, records):
        # The rate is derived from the expense's own currency and date — never left at the
        # field default, which would book a foreign receipt at par. An explicit rate wins
        # (an import replaying historical claims). Seeded demo rows (they carry an
        # `identifier`) degrade to the default instead of refusing to load.
        for record in records:
            if record.get("exchange_rate") is not None:
                continue
            company_id = _as_id(record.get("company"))
            if company_id is None:
                company = await get_user_company(None)
                company_id = company.id if company else None
            currency_id = _as_id(record.get("currency"))
            if currency_id is None and company_id:
                company = await get_model("Company").filter(id=company_id).first()
                currency_id = company.currency_id if company else None
            rate = await _rate_for(
                company_id, currency_id, record.get("date"),
                required=not record.get("identifier"),
            )
            if rate is not None:
                record["exchange_rate"] = rate
        return await super().create(records)

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        # Re-resolve when the currency or the date moved. Only a draft line can move them
        # (the report's freeze covers the rest), so a posted line's rate is never re-read.
        if "exchange_rate" not in vals and ("currency" in vals or "date" in vals or "company" in vals):
            ids = [r.id for r in records if r.id]
            await cls.refresh_exchange_rates(
                [line for line in await cls.filter(id__in=ids).all() if line.report_state in (None, "Draft")]
            )
        return result

    async def refresh_exchange_rates(cls, lines):
        """Re-read each line's rate for its own currency and date (raising, naming the
        currency, when a foreign one has no rate on file). Run while a line is editable and
        once more when its report is submitted — the moment its figures freeze for the
        approver — so a report never goes for approval carrying a rate nobody looked up."""
        by_rate = {}
        for line in lines:
            rate = await _rate_for(line.company_id, line.currency_id, line.date)
            if rate is not None and rate != line.exchange_rate:
                by_rate.setdefault(rate, []).append(line)
        for rate, group in by_rate.items():
            await cls.update(group, exchange_rate=rate)

    @Model.calculate("amount", "tax_amount", "exchange_rate", "company", "company__currency")
    async def compute_company_amounts(self):
        for record in self:
            await record.fetch_related("company", "company__currency")
            currency = record.company.currency if record.company else None
            rounding = currency.rounding if currency and currency.rounding else 0.01
            rate = record.exchange_rate or 1.0
            net = round_float(record.amount * rate, rounding=rounding)
            tax = round_float(record.tax_amount * rate, rounding=rounding)
            record.amount_company_currency = net
            record.tax_company_currency = tax
            record.total_company_currency = round_float(net + tax, rounding=rounding)

    async def get_default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("amount", "tax", "currency")
    async def compute_tax_amount(self):
        Tax = get_model("Tax")
        for record in self:
            if record.tax and record.amount:
                # `amount` is the NET (its own label says so): the tax is levied on it,
                # whatever the tax's computation method — rounded as every line's tax is
                # (Tax.compute_line). A tax with no distribution still shows an amount;
                # the distribution is only required at posting time.
                amounts = await Tax.compute_line(
                    [record.tax], 1, record.amount, currency=record.currency, from_net=True
                )
                record.tax_amount = amounts["tax"]
            else:
                record.tax_amount = 0.0

    @Model.calculate("amount", "tax_amount", "currency")
    async def compute_total(self):
        # Half up at the expense currency's own step — a dinar keeps its fils.
        await self.fetch_related("currency")
        for record in self:
            record.total = round_money(record.amount + record.tax_amount, record.currency)
