# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import date


class CurrencyRateConsolidation(Model):
    """Adds period-average rate resolution, needed by consolidation to translate
    income and expense at the average rate for the period (IAS 21 / ASC 830)."""

    __inherit__ = "CurrencyRate"

    async def get_average_rate(
        cls, currency_id: int, company_id: int, date_from: date, date_to: date
    ) -> float:
        """Average exchange rate for a currency over [date_from, date_to], expressed
        like get_rate (1 unit of currency = X units of company currency).

        Uses the mean of every rate record inside the window (a true period average
        when daily/periodic rates are loaded); falls back to the midpoint of the
        opening and closing spot rates when the window has no intermediate records.
        Consolidation stores the result on an editable ConsolidationRate row, so an
        analyst can replace it with a precise weighted-average rate."""
        Company = get_model("Company")
        company = await Company.filter(id=company_id).prefetch_related("currency").first()
        if company and company.currency and company.currency.id == currency_id:
            return 1.0

        rows = await cls.filter(
            Q(currency__id=currency_id) & Q(company__id=company_id)
            & Q(date__gte=date_from) & Q(date__lte=date_to)
        ).all()
        vals = [r.rate for r in rows if r.rate]
        if vals:
            return sum(vals) / len(vals)

        # Consolidating a subsidiary at a guessed parity rate misstates the group.
        open_rate = await cls.get_rate(currency_id, company_id, date_from, required=True)
        close_rate = await cls.get_rate(currency_id, company_id, date_to, required=True)
        return (open_rate + close_rate) / 2.0
