# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise

from fullfinity.engine.base import *
from fullfinity.modules.invoicing.models._ach import (
    ACCOUNT_UNUSABLE_CODES, ach_return_choices, ach_return_code,
)


class AchReturnWizard(Model):
    """Record that the payee's bank sent back an ACH entry we originated.

    A returned PAYMENT never reached the vendor: it is cancelled, which reverses its journal
    entry and reopens the bills it paid. A returned PRENOTE proved nothing. Either way, when
    the reason means the account cannot receive money (closed, no such account, invalid
    number…), the account is marked Failed and ACH stops using it until it is corrected.
    """

    _transient = True
    _verbose_name = "Record ACH Return"

    payment = ManyToOne("Payment", related_name="ach_return_wizards", on_delete="CASCADE", description="Payment")
    bank_account = ManyToOne(
        "BankAccount", related_name="ach_return_wizards", on_delete="CASCADE", description="Bank Account",
    )
    reason = Selection(choices=ach_return_choices(), required=True, description="Return Reason")
    return_date = Date(required=True, default=lambda self: company_today(), description="Returned On")

    async def action_apply(self):
        await self.fetch_related("payment", "bank_account")
        code = ach_return_code(self.reason)
        account = self.bank_account
        if self.payment:
            payment = self.payment
            await payment.fetch_related("payment_batch", "bank_account")
            if payment.state != "Posted" or not payment.payment_batch or payment.payment_batch.state != "Generated":
                raise UserError(t("Only a posted payment sent in a generated ACH file can be returned."))
            account = payment.bank_account
            await payment.cancel()
            await payment.update(ach_return=self.reason, ach_return_date=self.return_date)
        elif account is None:
            raise UserError(t("Choose the payment or bank account that was returned."))
        elif account.ach_prenote_status != "Pending":
            raise UserError(t("Only an account with a pending prenote can have its prenote returned."))
        elif code not in ACCOUNT_UNUSABLE_CODES:
            # A prenote sent back for a reason about the entry rather than the account
            # proved nothing either way: send it again.
            await account.update(ach_prenote_status="Not Sent", ach_prenote_date=None)

        failed = account is not None and code in ACCOUNT_UNUSABLE_CODES
        if failed:
            await account.update(ach_prenote_status="Failed", ach_failure=self.reason)
        return {
            "type": "close",
            "reload": True,
            "notify": (
                t("Return recorded. The vendor's bank account is marked failed until its details are corrected.")
                if failed else t("Return recorded.")
            ),
        }
