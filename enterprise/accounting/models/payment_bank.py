# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


def _ref_id(value):
    """The id a relational write names — a write may carry a record, an `{id: …}` dict from
    the client, or the bare id."""
    if isinstance(value, Model):
        return value.id
    if isinstance(value, dict):
        return value.get("id")
    return value


# The fields that say HOW a payment reaches its payee. They are routing, not accounting: a
# posted payment's amount and accounts are frozen, but these stay writable until the payment
# has actually been dispatched (its bank file generated, its check printed).
DISPATCH_FIELDS = ("payment_method", "bank_account", "payment_batch")


class PaymentBank(Model):
    """A payment carries how it is paid (its Payment Method), the payee bank account it is
    paid to, and — for a bank-file method — the batch it was sent in."""

    __inherit__ = "Payment"

    # A payment is batched or printed AFTER it posts, so the dispatch fields must stay
    # writable on a Posted payment. Matching rules' exemptions are a union, so this rule
    # leaves them open without restating (or overriding) the base freeze; `update` below
    # closes them once the payment has been dispatched.
    _controlled_edits = [{
        "id": "bank_payment_dispatch",
        "condition": "Q(state='Posted')",
        "exclusions": list(DISPATCH_FIELDS),
    }]

    payment_method = ManyToOne(
        "PaymentMethod",
        related_name="payments",
        on_delete="RESTRICT",
        description="Payment Method",
        hint="How the payment reaches the payee. Defaults from the vendor, then the bank journal.",
        calculate="compute_payment_method", store=True, readonly=False,
    )
    bank_account = ManyToOne(
        "BankAccount",
        related_name="payments",
        on_delete="SET NULL",
        description="Recipient Bank Account",
        hint="The payee's account a bank-file payment is sent to. Defaults to the payee's only "
        "account in the payment's currency.",
        filter="Q(contact=contact)",
        calculate="compute_bank_account", store=True, readonly=False,
    )
    payment_batch = ManyToOne(
        "PaymentBatch",
        related_name="payments",
        on_delete="SET NULL",
        description="Payment Batch",
        clone=False,
    )
    # Read through for the form's visibility rules, which see only this record's own values.
    payment_method_code = Char(
        max_length=32, related_field="payment_method__code", store=False, description="Payment Method Code",
    )
    payment_batch_state = Selection(
        choices=["Draft", "Generated"], related_field="payment_batch__state", store=False,
        description="Payment Batch Status",
    )

    @Model.calculate("type", "contact", "journal")
    async def compute_payment_method(self):
        """An outgoing payment is made the vendor's preferred way, else the bank journal's.
        An incoming one has no method: methods are how WE pay."""
        sends = [r for r in self if r.type == "Send"]
        contact_ids = {r.contact_id for r in sends if r.contact_id}
        journal_ids = {r.journal_id for r in sends if r.journal_id}
        preferred = {
            c.id: c.vendor_payment_method_id
            for c in (await get_model("Contact").filter(id__in=list(contact_ids)).all() if contact_ids else [])
        }
        journal_default = {
            j.id: j.outbound_payment_method_id
            for j in (await get_model("Journal").filter(id__in=list(journal_ids)).all() if journal_ids else [])
        }
        wanted = {mid for mid in (*preferred.values(), *journal_default.values()) if mid}
        methods = {
            m.id: m for m in (await get_model("PaymentMethod").filter(id__in=list(wanted)).all() if wanted else [])
        }
        for record in self:
            if record.type != "Send":
                record.payment_method = None
                continue
            method_id = preferred.get(record.contact_id) or journal_default.get(record.journal_id)
            record.payment_method = methods.get(method_id)

    @Model.calculate("type", "contact", "currency")
    async def compute_bank_account(self):
        """The payee's account when exactly one fits the payment's currency (one in that
        currency, or with none set). Two candidates is a choice the user makes."""
        sends = [r for r in self if r.type == "Send" and r.contact_id]
        contact_ids = list({r.contact_id for r in sends})
        by_contact = {}
        for account in (await get_model("BankAccount").filter(contact__in=contact_ids).all() if contact_ids else []):
            by_contact.setdefault(account.contact_id, []).append(account)
        for record in self:
            if record.type != "Send" or not record.contact_id:
                record.bank_account = None
                continue
            fits = [
                a for a in by_contact.get(record.contact_id, [])
                if not a.currency_id or not record.currency_id or a.currency_id == record.currency_id
            ]
            record.bank_account = fits[0] if len(fits) == 1 else None

    async def update(cls, records, **vals):
        touched = [f for f in DISPATCH_FIELDS if f in vals]
        if touched:
            for record in records:
                if not await record._dispatch_changes(vals, touched):
                    continue
                reason = await record._dispatch_lock_reason()
                if reason:
                    raise UserError(reason)
        return await super().update(records, **vals)

    async def _dispatch_changes(self, vals, touched):
        """Whether `vals` really changes any dispatch field on this record."""
        current = {
            "payment_method": self.payment_method_id,
            "bank_account": self.bank_account_id,
            "payment_batch": self.payment_batch_id,
        }
        return any(_ref_id(vals[name]) != current[name] for name in touched)

    async def _dispatch_lock_reason(self):
        """Why this payment's dispatch can no longer change, or None. A module that sends
        payments some other way (printing checks) adds its own reason and calls super()."""
        if self.payment_batch_id:
            await self.fetch_related("payment_batch")
            if self.payment_batch.state == "Generated":
                return t(
                    "Payment {ref} is in a bank file that has already been generated — its "
                    "method, recipient account and batch can't change.",
                    ref=self.number or self.id,
                )
        return None
