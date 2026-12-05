# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from calendar import monthrange
from datetime import date, timedelta

from fullfinity.engine.utils import round_float


# How an instalment's due date is worked out from the document date (PaymentTermLine).
DAYS_AFTER_INVOICE_DATE = "Days After Invoice Date"
DAYS_AFTER_END_OF_MONTH = "Days After End of Month"
DAY_OF_FOLLOWING_MONTH = "Day of Following Month"


class PaymentTerm(Model):
    _verbose_name = "Payment Term"
    name = Char(
        max_length=255,
        description="Name of the Payment Term",
        required=True,
        translate=True,
    )
    description = Text(
        description="Detailed Description of the Payment Term",
    )
    active = Boolean(
        description="Is Active",
        default=True,
    )
    lines = OneToMany(
        "PaymentTermLine",
        related_name="payment_term",
        description="Payment Term Lines",
        clone=True,
    )

    async def for_contact(cls, contact, side: str, company_id=None):
        """The terms `contact` trades on, on `side` ("Sale" or "Purchase") — THE answer.

        The commercial entity's own customer/vendor terms, else the company's configured
        default for that side. Every document derives its terms from this. The default
        used to reach only a new invoice opened in the form and the till's own lookup —
        so an order, or anything billed from one, never saw it.
        """
        terms = None
        if contact is not None:
            terms = (
                await contact.get_vendor_payment_terms()
                if side == "Purchase"
                else await contact.get_customer_payment_terms()
            )
        if terms or not company_id:
            return terms
        default_id = await get_model("CompanyConfig").get_value(
            "default_vendor_payment_terms" if side == "Purchase" else "default_customer_payment_terms",
            company_id,
        )
        return await cls.filter(id=default_id).first() if default_id else None

    async def final_due_date(self, document_date):
        """When a document dated `document_date` under these terms is due in FULL — its
        last instalment. THE answer a document's due date is derived from
        (FinancialDocument.compute_due_date); nine places used to work it out by hand,
        and every document raised without the form was due the day it was issued.
        Terms with no lines are due on the document date."""
        if document_date is None:
            return None
        await self.fetch_related("lines")
        if not self.lines:
            return document_date
        return max(line.due_date_for(document_date) for line in self.lines)

    async def schedule(self, total: float, document_date, rounding: float = 0.01, *, exchange_rate: float) -> list:
        """The instalments a document of `total`, dated `document_date`, falls due in:
        [(due_date, amount)], amounts adding up to `total` exactly — THE answer posting
        splits the receivable/payable by.

        In sequence order, a line takes its fixed amount if it has one, else its percentage
        of the total; the LAST line takes whatever is left, so rounding never leaves the
        schedule a cent short. A non-last line with neither has no amount to take and is
        refused. Each instalment falls due on its own line's date
        (`PaymentTermLine.due_date_for`). (Posting used to honour percentages only: "100 now,
        the rest in 30 days" posted 0 now.)

        `total` is in the document's currency, and so is every instalment. A line's fixed
        amount is in the company's (terms belong to no company, so they are read in the
        currency of the company whose document they schedule), so it is put in the
        document's at `exchange_rate` — the document's own (1 unit of the document's
        currency = `exchange_rate` of the company's), the one its entry is booked at. "$100
        now" on a euro invoice is €92 now, not €100. Required, so no caller can schedule
        without saying what the document's money is worth.
        """
        await self.fetch_related("lines")
        lines = sorted(self.lines or [], key=lambda line: (line.sequence, line.id))
        if not lines:
            return [(document_date, total)]
        sign = -1.0 if total < 0 else 1.0
        remaining = abs(total)
        result = []
        for index, line in enumerate(lines):
            if index == len(lines) - 1:
                amount = remaining
            elif line.fixed_amount:
                amount = min(round_float(line.fixed_amount / (exchange_rate or 1.0), rounding=rounding), remaining)
            elif line.percentage:
                amount = min(round_float(abs(total) * line.percentage / 100, rounding=rounding), remaining)
            else:
                raise UserError(
                    t(
                        "The payment terms '{name}' have an instalment with neither an amount nor a "
                        "percentage before the last one, so it can't be told what to collect.",
                        name=self.name,
                    )
                )
            remaining = round_float(remaining - amount, rounding=rounding)
            result.append((line.due_date_for(document_date), sign * amount))
        return result


class PaymentTermLine(Model):
    _verbose_name = "Payment Term Line"
    payment_term = ManyToOne(
        "PaymentTerm",
        related_name="lines",
        required=True,
        description="Payment Term",
        on_delete="CASCADE",
    )
    sequence = Integer(
        description="Sequence of Execution",
        default=10,
    )
    name = Char(
        max_length=255,
        description="Name of the Term Line",
    )
    percentage = Float(
        description="Percentage of the Total Amount",
        required=False,
    )
    fixed_amount = Monetary(
        description="Fixed Amount to Pay",
        required=False,
        currency_field="currency",
        hint="A document in another currency pays its equivalent at the document's exchange rate.",
    )
    # The currency the fixed amount is written in: a payment term belongs to no company, so
    # it is read in the currency of the company reading it — and applied to a document in
    # another currency at the document's exchange rate (`PaymentTerm.schedule`).
    currency = ManyToOne(
        "Currency",
        related_name="payment_term_lines_currency",
        description="Currency",
        calculate="compute_currency",
        store=False,
        on_delete="SET NULL",
    )
    days = Integer(
        description="Days",
        required=False,
        default=0,
        hint="Days after the invoice date, or after the end of its month, as the due date computation says.",
    )
    due_date_computation = Selection(
        choices=[DAYS_AFTER_INVOICE_DATE, DAYS_AFTER_END_OF_MONTH, DAY_OF_FOLLOWING_MONTH],
        description="Due Date Computation",
        default=DAYS_AFTER_INVOICE_DATE,
        hint=(
            "Days After Invoice Date: the invoice date plus the days. "
            "Days After End of Month: the last day of the invoice's month plus the days (30 days end of month). "
            "Day of Following Month: the chosen day of the month after the invoice date plus the days "
            "(the 10th of next month)."
        ),
    )
    day_of_month = Integer(
        description="Day of Month",
        nullable=True,
        hint="The day of the following month the instalment falls due on. A day the month doesn't have falls on its last day.",
    )

    @Model.calculate()
    async def compute_currency(self):
        await assign_company_currency(self)

    @Model.validate("due_date_computation", "day_of_month", "days")
    async def validate_day_of_month(self):
        if self.due_date_computation == DAY_OF_FOLLOWING_MONTH and (
            self.day_of_month is None or not 1 <= self.day_of_month <= 31
        ):
            raise ValidationError(
                t("Choose the day of the following month the instalment falls due on, from 1 to 31.")
            )
        if self.days < 0:
            raise ValidationError(t("The number of days can't be negative."))

    def due_date_for(self, document_date):
        """When this instalment of a document dated `document_date` falls due — THE answer
        both the schedule and a document's final due date read.

        - Days After Invoice Date: the document date plus `days`.
        - Days After End of Month: the last day of the document's month plus `days`
          ("30 days end of month": an invoice of 15 January is due 2 March).
        - Day of Following Month: `day_of_month` of the month after the one the document
          date plus `days` falls in ("the 10th of next month"); a day the month doesn't
          have (the 31st of April) is its last day.
        """
        days = self.days
        if self.due_date_computation == DAYS_AFTER_END_OF_MONTH:
            month_end = date(
                document_date.year, document_date.month,
                monthrange(document_date.year, document_date.month)[1],
            )
            return month_end + timedelta(days=days)
        if self.due_date_computation == DAY_OF_FOLLOWING_MONTH:
            base = document_date + timedelta(days=days)
            year, month = (base.year + 1, 1) if base.month == 12 else (base.year, base.month + 1)
            return date(year, month, min(self.day_of_month or 1, monthrange(year, month)[1]))
        return document_date + timedelta(days=days)
