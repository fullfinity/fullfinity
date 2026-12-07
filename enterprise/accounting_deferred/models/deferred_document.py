# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


# A refund is the same deferral with the opposite sign: a credit note reverses revenue, a
# debit note (from a vendor) reverses expense.
_REVERSALS = ("Credit Note", "Debit Note")


class FinancialDocumentDeferred(Model):
    """Adds the 'Defer' action to a posted invoice/bill: generate a deferred entry that
    spreads the document's net amount across future periods."""

    __inherit__ = "FinancialDocument"

    deferred_entries = OneToMany(
        "DeferredEntry", related_name="source_document", description="Deferred Entries"
    )

    async def deferrable_by_account(self):
        """{account_id: (account, signed net, signed company net)} — the net this document
        posted to each income/expense account, in its own currency and as booked in the
        company's. Signed as a deferral reads it: positive for an invoice or bill, negative
        for the credit or debit note that reverses one.

        The account is the one the posting actually used (the tax rule's mapping applied), so
        the deferral moves the money out of the account it landed in. The company net is read
        from the document's own journal entry — what it actually booked there, each line
        converted on its own — so a deferral of all of it moves exactly that (None while the
        document has no posted entry)."""
        await self.fetch_related("currency", "tax_rule", "lines", "lines__account", "entry")
        sign = -1.0 if self.type in _REVERSALS else 1.0
        rounding = (self.currency.rounding if self.currency else None) or 0.01
        result = {}
        for line in self.lines or []:
            if line.display_type != "Product" or not line.account:
                continue
            account = line.account
            if self.tax_rule:
                account = await self.tax_rule.map_account(account)
            previous = result.get(account.id, (account, 0.0))[1]
            result[account.id] = (account, round_float(previous + line.subtotal, rounding=rounding))
        booked = await self._booked_by_account() if self.entry and self.entry.state == "Posted" else {}
        return {
            aid: (acc, sign * net, booked.get(aid))
            for aid, (acc, net) in result.items() if net
        }

    async def _booked_by_account(self):
        """{account_id: signed company-currency amount} this document's journal entry booked to
        each account, tax lines aside — credit side for a customer document, debit side for a
        vendor one, so an invoice reads positive and the note reversing it negative."""
        customer_side = self.type in ("Customer Invoice", "Credit Note")
        # The general ledger is read as the system: a billing user may defer a document
        # without holding journal rights (as posting it did not need them either).
        with elevate():
            lines = await get_model("JournalEntryLine").filter(
                entry=self.entry_id, tax__isnull=True
            ).all()
        await self.fetch_related("company", "company__currency")
        step = (self.company.currency.rounding if self.company and self.company.currency else None) or 0.01
        booked = {}
        for line in lines:
            amount = (line.credit - line.debit) if customer_side else (line.debit - line.credit)
            booked[line.account_id] = round_float(booked.get(line.account_id, 0.0) + amount, rounding=step)
        return booked

    async def cancel(self):
        """Cancelling the document cancels what was deferred from it (see
        `DeferredEntry.cancel_with_source`)."""
        result = await super().cancel()
        for entry in await get_model("DeferredEntry").filter(
            source_document=self.id, state__neq="Cancelled"
        ).all():
            await entry.cancel_with_source()
        return result

    async def action_defer(self):
        """Generate draft deferred entries from this posted document — Revenue for a
        customer-side document, Expense for a vendor-side one — one per income/expense
        account it posted to, each pre-filled with that account's net, the currency, the
        date and a Miscellaneous journal. The user sets the number of periods and confirms:
        confirming moves the net out of income/expense into the deferral account (the
        document already booked it there in full) and builds the recognition schedule that
        brings it back period by period.

        A document is deferred once. A second deferral would book the same income a second
        time, so it is refused rather than left for the recognition job to double."""
        entries = await self._deferral_drafts()
        if len(entries) == 1:
            return await get_action(model="DeferredEntry", record_id=entries[0].id)
        return await get_action(
            identifier="deferred_entry_action",
            global_filter=f"Q(source_document__eq={self.id})",
        )

    async def defer_over(self, start_date, periods=None, end_date=None):
        """Defer this posted document NOW — for code that already knows the service period (a
        subscription invoice covering a year). Given `end_date` (the period's last day), it is
        spread By Day from `start_date` to `end_date`, each month taking its share of the days;
        given `periods` instead, straight-line over that many months from `start_date`. The
        same entries the Defer button drafts, confirmed: confirming posts the one
        reclassification out of income, so nothing else may post one."""
        entries = await self._deferral_drafts(start_date=start_date, periods=periods, end_date=end_date)
        for entry in entries:
            await entry.action_confirm()
        return entries

    async def _deferral_drafts(self, start_date=None, periods=None, end_date=None):
        """The draft entries for this document, one per income/expense account. The single
        place a document's deferral is shaped — the button and `defer_over` both come here, so
        the currency, accounts and amounts cannot differ between them."""
        if self.state != "Posted":
            raise UserError("Post the document before deferring it.")
        DeferredEntry = get_model("DeferredEntry")
        if await DeferredEntry.filter(source_document=self.id, state__neq="Cancelled").exists():
            raise UserError("This document has already been deferred.")
        is_revenue = self.type in ("Customer Invoice", "Credit Note")
        nets = await self.deferrable_by_account()
        if not nets:
            raise UserError("This document has no income or expense lines to defer.")
        await self.fetch_related("currency", "company")
        journal = await get_model("Journal").resolve_default(self.company_id, "Miscellaneous")
        label = self.number or self.type
        if end_date:
            schedule = {"method_number": 1, "method_period": "By Day", "end_date": end_date}
        elif periods:
            schedule = {"method_number": periods, "method_period": "Monthly"}
        else:
            schedule = {}
        entries = []
        for account, net, _company_net in nets.values():
            name = t("Deferred: {document}", document=label)
            if len(nets) > 1:
                name = t("Deferred: {document} ({account})", document=label, account=account.name)
            entries.append(
                (await DeferredEntry.create(
                    name=name,
                    deferral_type="Revenue" if is_revenue else "Expense",
                    start_date=start_date or self.date,
                    total_amount=net,
                    currency=self.currency,
                    company=self.company,
                    journal=journal,
                    recognition_account=account,
                    source_document=self,
                    **schedule,
                ))[0]
            )
        return entries
