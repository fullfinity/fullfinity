# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import register_currency_converter
from datetime import date


class CurrencyRate(Model):
    """
    Stores historical exchange rates for currencies.
    Rate is expressed as: 1 unit of currency = rate units of company currency.
    """

    _verbose_name = "Currency Rate"
    _name_field = "currency"
    _order_by = ["date DESC"]
    _unique_together = [("currency", "company", "date")]

    currency = ManyToOne(
        "Currency",
        related_name="rates",
        required=True,
        description="Currency",
        on_delete="CASCADE",
    )
    company = ManyToOne(
        "Company",
        related_name="currency_rates",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    date = Date(
        description="Date",
        required=True,
        default=lambda self: company_today(),
        index=True,
    )
    rate = Float(
        description="Rate",
        required=True,
        precision=10,
        hint="Exchange rate: 1 unit of this currency = X units of company currency",
    )
    inverse_rate = Float(
        description="Inverse Rate",
        calculate="compute_inverse_rate",
        store=True,
        precision=10,
        hint="Inverse rate: 1 unit of company currency = X units of this currency",
    )

    @Model.calculate("rate")
    async def compute_inverse_rate(self):
        """Compute the inverse rate for convenience."""
        for record in self:
            if record.rate and record.rate != 0:
                record.inverse_rate = 1.0 / record.rate
            else:
                record.inverse_rate = 0.0

    async def get_rate(
        cls, currency_id: int, company_id: int, as_of_date: date = None, required: bool = False
    ):
        """The rate for a currency on a date: 1 unit of it = N units of the company's currency.

        Resolves to the most recent rate on or before `as_of_date`, so a weekend or a public
        holiday correctly carries Friday's number forward. Rates carry FORWARD only: a rate
        holds from its own date until a newer one supersedes it, and a date earlier than every
        rate on file is simply unanswered. Reaching backwards was tried and removed — it makes
        one rate cover dates it never applied to, so a single row silently values documents
        from any point in the past.

        WHEN NOTHING ANSWERS this returns **None**, or raises when `required`. It used to
        return 1.0, which is the bug this signature exists to kill: 1.0 is a *plausible*
        number nobody measured — it asserts the two currencies are at par — and it multiplies
        silently, so a foreign-currency document dated before the first rate booked at par and
        looked entirely correct. `None` cannot be multiplied by accident, which forces every
        caller to say what it wants instead of inheriting a wrong answer. The fix for a
        back-dated document is one rate row dated on or before it; carry-forward covers
        everything after.

        `required=True` for anything that books or values money -- documents, payments,
        revaluation, consolidation, reconciliation. `required=False` only where a missing rate
        must degrade rather than stop: list and kanban money totals, and storefront pricing,
        where raising would take out a whole page render over one unconfigured currency.

        The company's own currency is always 1.0 and never raises -- that is the legitimate 1.0,
        and it is checked before anything else.
        """
        if as_of_date is None:
            as_of_date = await company_today(company_id)

        Company = get_model("Company")
        company = await Company.filter(id=company_id).prefetch_related("currency").first()
        if company and company.currency and company.currency.id == currency_id:
            return 1.0

        rate_record = (
            await cls.filter(Q(currency__id=currency_id) & Q(company__id=company_id) & Q(date__lte=as_of_date))
            .order_by("date DESC")
            .first()
        )

        if rate_record:
            return rate_record.rate

        if required:
            # `include_archived`: a currency you do not trade in ships INACTIVE, and a rate is
            # most often missing for exactly those. Without it the lookup came back empty and
            # the message named the raw id — "No 144 exchange rate on file".
            currency = await get_model("Currency").filter(id=currency_id).include_archived().first()
            name = currency.name if currency else currency_id
            # Which of the two messages depends on whether the DATE is the problem or the
            # currency is. A document back-dated before the first rate on file is the common
            # case once automatic sync is on — sync records each day as it comes and cannot
            # fill in a day already past, so telling that user to switch it on (they have)
            # sends them to a setting that will never answer their question. Naming the
            # earliest rate says what actually happened in one clause.
            # Which message depends on whether the DATE is the problem or the currency is. A
            # document dated before the rate history starts is the common case once automatic
            # sync is on — sync records each day as it comes and cannot fill in a day already
            # past — so telling that user to switch it on (they have) sends them nowhere.
            # Naming the earliest rate on file says what actually happened in one clause.
            earliest = (
                await cls.filter(Q(currency__id=currency_id) & Q(company__id=company_id))
                .order_by("date ASC")
                .first()
            )
            if earliest:
                raise UserError(
                    t(
                        "No {currency} rate for {as_of} — the earliest on file is {earliest}. "
                        "Add one dated {as_of} or earlier under Currency Rates.",
                        currency=name,
                        as_of=readable_date(as_of_date),
                        earliest=readable_date(earliest.date),
                    )
                )
            raise UserError(
                t(
                    "No {currency} exchange rate on file. Add one under Currency Rates, or "
                    "switch on Automatic Exchange Rates in Invoicing setup.",
                    currency=name,
                )
            )
        return None

    async def convert(
        cls, amount: float, from_currency_id: int, to_currency_id: int, company_id: int,
        as_of_date: date = None, required: bool = True
    ):
        """
        Convert an amount from one currency to another.

        Args:
            amount: The amount to convert
            from_currency_id: Source currency ID
            to_currency_id: Target currency ID
            company_id: The company ID (for company currency reference)
            as_of_date: The date to use for exchange rates

        Returns:
            The converted amount
        """
        if from_currency_id == to_currency_id:
            return amount

        if as_of_date is None:
            as_of_date = await company_today(company_id)

        # Both relative to the company currency. With `required=False` a missing rate comes
        # back as None and the whole conversion is unanswerable -- say so, rather than
        # substituting a number for the half that happened to be on file.
        from_rate = await cls.get_rate(from_currency_id, company_id, as_of_date, required=required)
        to_rate = await cls.get_rate(to_currency_id, company_id, as_of_date, required=required)
        if from_rate is None or to_rate is None:
            return None

        if to_rate == 0:
            raise UserError("Target currency rate cannot be zero")

        # Convert: amount in from_currency * from_rate = amount in company currency
        # amount in company currency / to_rate = amount in to_currency
        company_amount = amount * from_rate
        converted_amount = company_amount / to_rate

        return converted_amount


async def _convert_via_currency_rate(
    amount: float, from_currency_id: int, to_currency_id: int, company_id: int,
    as_of_date: date = None, required: bool = False
):
    """Engine-facing converter — resolves the per-DB CurrencyRate class at call time.

    `required` arrives as False from the engine's display surfaces, which is the opposite of
    `CurrencyRate.convert`'s own default. That asymmetry is deliberate: booking money must fail
    loudly on a missing rate, and drawing a list total must not.
    """
    CurrencyRate = get_model("CurrencyRate")
    return await CurrencyRate.convert(
        amount, from_currency_id, to_currency_id, company_id, as_of_date, required=required
    )


# Give the engine's aggregate machinery a way to convert currencies without the
# engine depending on invoicing. See engine/currency_convert.py.
register_currency_converter(_convert_via_currency_rate)
