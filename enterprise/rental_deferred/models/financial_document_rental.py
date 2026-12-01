# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class FinancialDocumentRentalDeferred(Model):
    """Rental income is earned over the rental term, not when it is invoiced.

    A rental is invoiced up front (often before pickup) and its whole charge lands in income
    on the invoice. For the share of the term that runs past the end of the invoice's month,
    that is income not yet earned: posting the invoice therefore defers it — one deferred
    entry per rental and income account, spread By Day over the unearned part of the term and
    confirmed at once, which moves that share into deferred revenue (a liability) on the
    invoice date and releases it into income month by month as the term runs.

    This is the deferral engine's own mechanism (the same entry a user would create with
    Defer), applied automatically to what rental already knows: the term. Only the rental
    charge is spread — a damage charge or a late fee is earned when it is incurred. A credit
    note against a rental defers its negative share the same way, so a refund unwinds income
    in step with the term; cancelling the invoice cancels its deferral with it.
    """

    __inherit__ = "FinancialDocument"

    async def post(self):
        result = await super().post()
        if self.type in ("Customer Invoice", "Credit Note"):
            await self._defer_rental_income()
        return result

    async def _rental_billed_periods(self):
        """{invoice line id: (period start, period end)} for this document's lines that bill a
        rental's billing period."""
        await self.fetch_related("lines")
        ids = [line.id for line in self.lines or []]
        if not ids:
            return {}
        links = await get_model("FkRentalLineInvoiceLine").filter(
            Q(invoice_line__in=ids) & Q(period_start__isnull=False) & Q(period_end__isnull=False)
        ).all()
        return {link.invoice_line_id: (link.period_start, link.period_end) for link in links}

    async def _defer_rental_income(self):
        DeferredEntry = get_model("DeferredEntry")
        await self.fetch_related(
            "currency", "company", "tax_rule", "lines", "lines__account",
            "lines__rental_lines", "lines__rental_lines__order",
        )
        if await DeferredEntry.filter(source_document=self.id, state__neq="Cancelled").exists():
            return  # deferred by hand already — the engine refuses a second deferral anyway
        rounding = (self.currency.rounding if self.currency else None) or 0.01
        sign = -1.0 if self.type == "Credit Note" else 1.0

        # {(order id, account id, first day, last day): [order, account, unearned net]}
        groups = {}
        RentalOrder = get_model("RentalOrder")
        periods = await self._rental_billed_periods()
        for line in self.lines or []:
            # The rental CHARGE is the line carrying the rented product. A damage charge
            # links to the same rental line but bills no product, and is earned when the
            # damage is — so it is not spread over the term.
            if line.display_type != "Product" or not line.product_id or not line.account:
                continue
            rental_lines = list(line.rental_lines or [])
            if not rental_lines or not rental_lines[0].order:
                continue
            order = rental_lines[0].order
            period = periods.get(line.id)
            if period:
                # A rental billed by the period earns each invoice line over the period it
                # bills — billed in arrears that period has run; billed in advance, the part
                # past this invoice's month is deferred.
                unearned = RentalOrder.unearned_part(*RentalOrder.period_days(*period), self.date)
            else:
                unearned = order.unearned_term(self.date)
            if not unearned:
                continue
            start, last, term_days = unearned
            account = line.account
            if self.tax_rule:
                account = await self.tax_rule.map_account(account)
            share = line.subtotal * ((last - start).days + 1) / term_days
            key = (order.id, account.id, start, last)
            entry = groups.setdefault(key, [order, account, 0.0, start, last])
            entry[2] += share

        if not groups:
            return
        journal = await get_model("Journal").resolve_default(self.company_id, "Miscellaneous")
        label = self.number or self.type
        # The deferral is a trusted consequence of posting the invoice; its schedule and GL
        # entries are written as the system, as the deferred engine's own recognition is.
        with elevate():
            for order, account, net, start, last in groups.values():
                amount = round_float(sign * net, rounding=rounding)
                if not amount:
                    continue
                entry = await DeferredEntry.create(
                    name=t("Rental {order}: {document}", order=order.name, document=label),
                    deferral_type="Revenue",
                    method_period="By Day",
                    method_number=1,
                    start_date=start,
                    end_date=last,
                    total_amount=amount,
                    currency=self.currency,
                    company=self.company,
                    journal=journal,
                    recognition_account=account,
                    source_document=self,
                    rental_order=order,
                )
                await entry.action_confirm()
