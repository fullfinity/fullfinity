# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import date, timedelta

from fullfinity.engine.base import *
from fullfinity.enterprise.accounting.models._bank_codes import normalize_domestic

# Nacha: live entries may follow a prenote once three banking days have passed after its
# settlement without a return.
PRENOTE_WAIT_BANKING_DAYS = 3


def add_banking_days(start: date, days: int) -> date:
    """`start` plus `days` weekdays. Federal holidays are not skipped, so the wait can end a
    day early around one — the cost is a payment sent the day a late return might still
    arrive, which the return flow then reverses."""
    current = start
    remaining = days
    while remaining > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            remaining -= 1
    return current


class BankAccountNacha(Model):
    """A payee account's standing for ACH: whether a prenote proved it, and whether a
    return said it cannot receive money."""

    __inherit__ = "BankAccount"

    ach_prenote_status = Selection(
        choices=["Not Sent", "Pending", "Verified", "Failed"],
        default="Not Sent",
        description="ACH Status",
        hint="Pending: a prenote was sent. Verified: three banking days passed without a return. "
        "Failed: a return said this account cannot receive payments — correct it to clear.",
    )
    ach_prenote_date = Date(description="Prenote Sent For")
    ach_failure = Char(max_length=64, description="ACH Failure", hint="The return that failed this account.")

    async def update(cls, records, **vals):
        # Corrected details are a different account as far as the bank is concerned: it has
        # to be proven again, and a failure on the old details no longer applies.
        if "ach_prenote_status" not in vals:
            changed = [r for r in records if r.ach_prenote_status != "Not Sent" and r._ach_details_change(vals)]
            if changed:
                await super().update(changed, ach_prenote_status="Not Sent", ach_prenote_date=None, ach_failure=None)
        return await super().update(records, **vals)

    def _ach_details_change(self, vals):
        """Whether `vals` changes what the bank routes on. The masked placeholder a form sends
        back for an untouched account number is not a change."""
        number = vals.get("account_number")
        if number and set(number) != {"•"} and normalize_domestic(number) != self.account_number:
            return True
        if "routing_number" in vals and normalize_domestic(vals["routing_number"]) != (self.routing_number or ""):
            return True
        return "account_type" in vals and vals["account_type"] != self.account_type

    async def _ach_mature_prenote(self):
        """Promote a pending prenote to Verified once its wait is over. Returns the status."""
        if (self.ach_prenote_status == "Pending" and self.ach_prenote_date
                and add_banking_days(self.ach_prenote_date, PRENOTE_WAIT_BANKING_DAYS) <= await company_today(self.company_id)):
            await self.update(ach_prenote_status="Verified")
        return self.ach_prenote_status

    async def cron_verify_ach_prenotes(cls):
        """Daily: verify every prenote whose wait has passed without a return."""
        with elevate():
            pending = await cls.filter(ach_prenote_status="Pending").all()
            for account in pending:
                await account._ach_mature_prenote()

    async def action_record_ach_return(self):
        """Record a bank's return of a prenote sent to this account."""
        return {
            "type": "wizard",
            "model": "AchReturnWizard",
            "title": t("Record ACH Return"),
            "ctx": {"default_bank_account": self.id},
        }
