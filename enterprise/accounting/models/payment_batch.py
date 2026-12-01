# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import base64

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_money


class PaymentBatch(Model):
    """A batch of outgoing vendor payments sent to the bank as ONE file.

    Every bank-file scheme works the same way — collect the posted vendor payments that
    use it, check each one has what the scheme needs, write the file, freeze the batch — so
    there is one batch, and the scheme is its Payment Method. The module that ships a
    `Bank File` method answers two questions for it, both cooperative overrides that check
    `self.payment_method.code` and pass anything else to `super()`:

    - `_payment_problem(payment)` — why this payment cannot go in this batch, or None.
    - `_build_bank_file()` — the file: `(filename, mimetype, bytes)`.
    """

    _verbose_name = "Payment Batch"
    _track = True
    _order_by = ["id DESC"]
    _collaborate = True

    # Once generated the file is issued — freeze the batch. state/file/date are what
    # generating (and an admin's reset) writes, so they stay writable.
    _controlled_edits = [{
        "exclusions": ["state", "file", "generated_date"],
        "condition": "Q(state__in=['Generated'])",
    }]

    name = Char(max_length=64, description="Reference")
    state = Selection(choices=["Draft", "Generated"], default="Draft", description="Status", clone=False)

    payment_method = ManyToOne(
        "PaymentMethod",
        related_name="payment_batches",
        on_delete="RESTRICT",
        required=True,
        description="Payment Method",
        filter="Q(kind='Bank File')",
        hint="The bank-file scheme this batch is sent in.",
    )
    # Read through for the form's visibility rules (a scheme's own buttons and sections).
    payment_method_code = Char(
        max_length=32, related_field="payment_method__code", store=False, description="Payment Method Code",
    )
    journal = ManyToOne(
        "Journal",
        related_name="payment_batches",
        on_delete="RESTRICT",
        required=True,
        description="Bank Journal",
        hint="The company bank journal (and its account) the payments are made from.",
        # A bank file debits a bank account, so only a Bank journal carries the account
        # details the file is built from.
        filter="Q(type='Bank')",
    )
    execution_date = Date(
        required=True,
        default=lambda self: company_today(),
        description="Requested Execution Date",
        hint="The day the bank is asked to make the payments.",
    )
    company = ManyToOne(
        "Company",
        related_name="payment_batches",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
        description="Company",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payment_batches",
        on_delete="RESTRICT",
        description="Currency",
        calculate="compute_currency", store=True, readonly=False,
        hint="Only payments in this currency are collected. A scheme limited to one "
        "currency (SEPA: euros, ACH: US dollars) sets it.",
    )

    payments = OneToMany("Payment", related_name="payment_batch", description="Payments")
    file = File(description="Bank File", public=False)
    generated_date = Date(description="Generated On")

    payment_count = Integer(default=0, store=True, calculate="compute_totals", description="Payments")
    total_amount = Monetary(
        default=0.0, currency_field="currency", store=True, calculate="compute_totals", description="Total"
    )

    async def create(cls, records):
        for vals in records:
            method_id = vals.get("payment_method")
            method_id = method_id.id if isinstance(method_id, Model) else method_id
            method = await get_model("PaymentMethod").filter(id=method_id).first() if method_id else None
            if not vals.get("name"):
                today = await company_today(vals.get("company"))
                vals["name"] = f"{(method.code if method else 'BATCH').upper()}-{today:%Y%m%d}"
        return await super().create(records)

    @Model.calculate("payment_method", "company")
    async def compute_currency(self):
        """A single-currency scheme's own currency (SEPA: euros, ACH: US dollars); otherwise
        the company's."""
        await self.fetch_related("payment_method", "payment_method__currency", "company", "company__currency")
        for record in self:
            if record.payment_method and record.payment_method.currency_id:
                record.currency = record.payment_method.currency
            elif record.company:
                record.currency = record.company.currency
            else:
                record.currency = None

    @Model.calculate("payments", "payments__total_amount", "currency")
    async def compute_totals(self):
        await self.fetch_related("currency")
        for record in self:
            pays = record.payments or []
            record.payment_count = len(pays)
            record.total_amount = round_money(sum(p.total_amount for p in pays), record.currency)

    # ── Scheme hooks ────────────────────────────────────────────────────────────────

    async def _payment_problem(self, payment):
        """Why `payment` cannot go in this batch, or None. The scheme's module adds its own
        reasons (an IBAN for SEPA, a valid routing number for ACH) and then calls super()."""
        if not payment.bank_account_id:
            return t("Payment {ref} has no recipient bank account.", ref=payment.number or payment.id)
        return None

    async def _other_entry_count(self):
        """Entries the file carries besides payments (an ACH prenote), so a batch of only
        those can still be sent. None in a scheme that has no such entries."""
        return 0

    async def _build_bank_file(self):
        """The bank file for this batch: `(filename, mimetype, content_bytes)`. Answered by
        the module that ships this batch's payment method."""
        await self.fetch_related("payment_method")
        raise ConfigurationError(
            t("No installed module writes bank files for the payment method {method}.",
              method=self.payment_method.name)
        )

    # ── Actions ─────────────────────────────────────────────────────────────────────

    async def action_collect_payments(self):
        """Pull every eligible unbatched payment into this batch: posted vendor (Send)
        payments of this company and currency that use this batch's payment method."""
        if self.state != "Draft":
            raise UserError(t("Payments can only be collected on a draft batch."))
        Payment = get_model("Payment")
        candidates = await Payment.filter(
            type="Send", state="Posted", company=self.company_id, currency=self.currency_id,
            payment_method=self.payment_method_id, payment_batch=None,
        ).all()
        eligible, skipped = [], []
        for payment in candidates:
            problem = await self._payment_problem(payment)
            (skipped if problem else eligible).append(problem or payment)
        if not eligible and not skipped:
            raise UserError(t(
                "No unbatched, posted vendor payments using this payment method match this "
                "batch's company and currency."
            ))
        if eligible:
            await Payment.update(eligible, payment_batch=self.id)
        if skipped:
            return {
                "type": "notify",
                "color": "orange",
                "title": t_plural("Collected {count} payment", "Collected {count} payments", count=len(eligible)),
                "message": t_plural(
                    "{count} payment was left out: {reasons}",
                    "{count} payments were left out: {reasons}",
                    count=len(skipped),
                    reasons=summarize_list(skipped, limit=3, separator=" "),
                ),
            }
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural("Collected {count} payment.", "Collected {count} payments.", count=len(eligible)),
        }

    async def action_generate(self):
        """Check every payment, write the scheme's file, and freeze the batch."""
        if self.state != "Draft":
            raise UserError(t("This batch has already generated its file."))
        with elevate():
            await self.fetch_related("payments", "payment_method", "currency")
            pays = list(self.payments or [])
            if not pays and not await self._other_entry_count():
                raise UserError(t("Add payments to the batch before generating the file."))
            method_currency = self.payment_method.currency_id
            if method_currency and self.currency_id != method_currency:
                await self.payment_method.fetch_related("currency")
                raise UserError(t(
                    "{method} pays in {currency} only — set the batch currency to {currency}.",
                    method=self.payment_method.name, currency=self.payment_method.currency.name,
                ))
            problems = []
            for payment in pays:
                problem = await self._payment_problem(payment)
                if problem:
                    problems.append(problem)
            if problems:
                raise UserError(summarize_list(problems, limit=3, separator=" "))

            filename, mimetype, content = await self._build_bank_file()
            b64 = base64.b64encode(content).decode("ascii")
            await self.update(
                file=f"{filename};{mimetype};base64,{b64}",
                state="Generated",
                generated_date=await company_today(self.company_id),
            )
        return {
            "type": "notify",
            "message": t_plural(
                "Bank file generated ({count} payment).",
                "Bank file generated ({count} payments).",
                count=len(pays),
            ),
        }

    async def action_reset_to_draft(self):
        """Reopen a generated batch whose file the bank did NOT accept, so it can be fixed
        and generated again. A file the bank executed must never be reset: its payments
        would be sent twice."""
        if self.state != "Generated":
            raise UserError(t("Only a generated batch can be reset."))
        await self.update(state="Draft", file="", generated_date=None)

    async def _default_get(cls, context=None):
        # Open with the bank journal this would have paid from (editable) rather than a
        # required blank — `Journal.resolve_default` already knows the answer.
        defaults = await super()._default_get(context)
        await get_model("Journal").apply_defaults(defaults, {"journal": 'Bank'})
        return defaults
