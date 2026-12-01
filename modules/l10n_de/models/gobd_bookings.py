# SPDX-License-Identifier: Apache-2.0
"""Posted bookings stay as they were booked (GoBD: Unveränderbarkeit).

The general product lets a cancelled invoice, payment or journal entry be reset to draft,
edited and posted again. A posted record has already been numbered and booked; reopening it
under the same number replaces what was booked with something else, and the original content
is no longer determinable — exactly what the German bookkeeping principles forbid (a booking
may only be corrected by a further, visible booking). For a company keeping German books, a
record that was ever posted (it holds a number) therefore cannot be reset: its cancellation
stays on file as the trace, and the correction is a credit note, a new document or a
correcting entry.
"""
from fullfinity.engine.base import *

from ._gobd import fill_reopenable, keeps_german_books

# `reopenable` says whether the record may be reset to draft: the Reset button's `visible`
# reads it (views/gobd_views.yaml), so a company keeping German books is not offered a button
# that can only refuse. The refusal in each `reset` stays the rule; the field is convenience.


class GobdFinancialDocument(Model):
    __inherit__ = "FinancialDocument"

    reopenable = Boolean(
        calculate="compute_gobd_reopenable",
        store=False,
        description="Can Be Reopened",
        hint="Whether this record may be reset to draft once cancelled.",
    )

    @Model.calculate("number", "company")
    async def compute_gobd_reopenable(self):
        await fill_reopenable(self)

    async def reset(self):
        if self.number and await keeps_german_books(self.company_id):
            raise UserError(
                t(
                    "{number} was posted, so it stays as it was issued. Correct it with a credit "
                    "note or a new document instead of reopening it.",
                    number=self.number,
                )
            )
        return await super().reset()


class GobdJournalEntry(Model):
    __inherit__ = "JournalEntry"

    reopenable = Boolean(
        calculate="compute_gobd_reopenable",
        store=False,
        description="Can Be Reopened",
        hint="Whether this record may be reset to draft once cancelled.",
    )

    @Model.calculate("number", "company")
    async def compute_gobd_reopenable(self):
        await fill_reopenable(self)

    async def reset_to_draft(self):
        if self.number and await keeps_german_books(self.company_id):
            raise UserError(
                t(
                    "{number} was posted, so it stays as it was booked. Post a correcting entry "
                    "instead of reopening it.",
                    number=self.number,
                )
            )
        return await super().reset_to_draft()


class GobdPayment(Model):
    __inherit__ = "Payment"

    reopenable = Boolean(
        calculate="compute_gobd_reopenable",
        store=False,
        description="Can Be Reopened",
        hint="Whether this record may be reset to draft once cancelled.",
    )

    @Model.calculate("number", "company")
    async def compute_gobd_reopenable(self):
        await fill_reopenable(self)

    async def reset(self):
        if self.number and await keeps_german_books(self.company_id):
            raise UserError(
                t(
                    "{number} was posted, so it stays as it was booked. Record a new payment "
                    "instead of reopening it.",
                    number=self.number,
                )
            )
        return await super().reset()
