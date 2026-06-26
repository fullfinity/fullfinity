from fullfinity.engine.base import *
from datetime import date


class CurrencyRate(Model):
    """
    Stores historical exchange rates for currencies.
    Rate is expressed as: 1 unit of currency = rate units of company currency.
    """

    _verbose_name = "Currency Rate"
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
        default=lambda self: date.today(),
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

    async def get_rate(cls, currency_id: int, company_id: int, as_of_date: date = None) -> float:
        """
        Get the exchange rate for a currency on a specific date.
        Returns the most recent rate on or before the given date.
        If no rate found, returns 1.0 (assuming same as company currency).

        Args:
            currency_id: The currency ID
            company_id: The company ID
            as_of_date: The date to get the rate for (defaults to today)

        Returns:
            The exchange rate as a float
        """
        if as_of_date is None:
            as_of_date = date.today()

        env = env_ctx.get()

        # Check if this is the company's currency (rate = 1.0)
        Company = get_model("Company")
        company = await Company.filter(id=company_id).prefetch_related("currency").first()
        if company and company.currency and company.currency.id == currency_id:
            return 1.0

        # Get the most recent rate on or before the given date
        rate_record = (
            await cls.filter(Q(currency__id=currency_id) & Q(company__id=company_id) & Q(date__lte=as_of_date))
            .order_by("date DESC")
            .first()
        )

        if rate_record:
            return rate_record.rate

        # Default to 1.0 if no rate found
        return 1.0

    async def convert(
        cls, amount: float, from_currency_id: int, to_currency_id: int, company_id: int, as_of_date: date = None
    ) -> float:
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
            as_of_date = date.today()

        # Get rates (both relative to company currency)
        from_rate = await cls.get_rate(from_currency_id, company_id, as_of_date)
        to_rate = await cls.get_rate(to_currency_id, company_id, as_of_date)

        if to_rate == 0:
            raise UserError("Target currency rate cannot be zero")

        # Convert: amount in from_currency * from_rate = amount in company currency
        # amount in company currency / to_rate = amount in to_currency
        company_amount = amount * from_rate
        converted_amount = company_amount / to_rate

        return converted_amount
