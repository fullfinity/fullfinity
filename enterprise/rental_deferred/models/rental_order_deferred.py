# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
import calendar
from datetime import timedelta


class RentalOrderDeferred(Model):
    """The rental term, as the books read it, and the deferrals spread over it."""

    __inherit__ = "RentalOrder"

    deferred_entry_count = Integer(
        aggregate=Count("deferred_entries", filter=Q(state__neq="Cancelled")),
        store=False,
        description="Deferred Revenue",
    )

    @staticmethod
    def period_days(period_start, period_end):
        """(first day, last day) of a billing period, both inclusive — its end is an instant,
        so the last day is the one before a midnight end."""
        first = period_start.date()
        last = (period_end - timedelta(microseconds=1)).date()
        return first, max(first, last)

    def rental_term(self):
        """(first day, last day) of the rental term, both inclusive.

        The end is an instant — goods due back at midnight on the 10th were rented through
        the 9th — so the last day is the day before it when it falls exactly on midnight."""
        first = self.rental_start.date()
        last = (self.rental_end - timedelta(microseconds=1)).date()
        return first, max(first, last)

    @staticmethod
    def unearned_part(first, last, invoice_date):
        """(first day, last day, days in the span) of the part of the span ``first``–``last``
        (inclusive) an invoice dated ``invoice_date`` has NOT earned by the close of its own
        month — None when the span ends within that month. See ``unearned_term``."""
        month_end = invoice_date.replace(day=calendar.monthrange(invoice_date.year, invoice_date.month)[1])
        start = max(first, month_end + timedelta(days=1))
        if start > last:
            return None
        return start, last, (last - first).days + 1

    def unearned_term(self, invoice_date):
        """(first day, last day, days in the term) of the part of the term an invoice dated
        ``invoice_date`` has NOT earned by the close of its own month — None when the whole
        term ends within that month.

        Rental income is earned straight-line over the term. An invoice keeps, as income of
        its month, the share of the term up to that month's end (including any part already
        run); everything after it is deferred and recognized day by day as the term runs.
        Month-end is the cut because that is the period the invoice is reported in — income
        for days inside it is that period's income whichever day the invoice falls on."""
        if not self.rental_end:
            # Open-ended: there is no term to spread over. Such a rental is billed by the
            # period, and each invoice line spreads over the period it bills.
            return None
        first, last = self.rental_term()
        return self.unearned_part(first, last, invoice_date)

    async def action_view_deferred_entries(self):
        return await get_action(
            identifier="deferred_entry_action",
            global_filter=f"Q(rental_order__eq={self.id})",
            # These ids ARE the answer — not a narrowing of the menu's own filter.
            replace_filter=True,
        )
