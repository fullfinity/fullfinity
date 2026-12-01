# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import is_zero, round_float


class ApplyCreditWizard(Model):
    """
    Transient wizard for applying a credit note/debit note OR unallocated payment to an invoice/bill.
    This creates reconciliation entries.
    """

    _transient = True
    _verbose_name = "Apply Credit"

    # Target document (invoice/bill to be paid)
    target_document = ManyToOne(
        "FinancialDocument",
        related_name="apply_credit_target_wizards",
        required=True,
        on_delete="CASCADE",
        description="Document to Pay",
    )

    # Credit document (credit note/debit note to apply) - optional
    credit_document = ManyToOne(
        "FinancialDocument",
        related_name="apply_credit_source_wizards",
        on_delete="CASCADE",
        description="Credit to Apply",
    )

    # Payment to apply - optional (for unallocated payments)
    payment = ManyToOne(
        "Payment",
        related_name="apply_credit_wizards",
        on_delete="CASCADE",
        description="Payment to Apply",
    )

    # Display fields (readonly info)
    target_number = Char(
        max_length=255,
        description="Invoice/Bill",
        readonly=True,
    )
    target_due = Monetary(
        description="Amount Due",
        readonly=True,
        currency_field="currency",
    )
    credit_number = Char(
        max_length=255,
        description="Credit Note",
        readonly=True,
    )
    credit_available = Monetary(
        description="Credit Available",
        readonly=True,
        currency_field="currency",
    )

    # Application fields
    amount = Monetary(
        description="Amount to Apply",
        required=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="apply_credit_wizards",
        description="Currency",
        on_delete="SET NULL",
    )
    memo = Char(
        max_length=255,
        description="Memo",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """
        Populate defaults from the target document and credit source (document or payment).
        """
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        env = env_ctx.get()

        target_id = context.get("default_target_document")
        credit_id = context.get("default_credit_document")
        payment_id = context.get("default_payment")

        if not target_id:
            return defaults

        # Must have either credit_document or payment
        if not credit_id and not payment_id:
            return defaults

        target = await get_model("FinancialDocument").filter(id=target_id).first()
        if not target:
            return defaults

        await target.fetch_related("currency", "contact", "company")

        # Set target document info
        defaults["target_document"] = target_id
        defaults["target_number"] = target.number or ""
        defaults["target_due"] = float(target.total_due)

        # Set currency from target document. Assign the record: serialize() renders it with
        # the symbol/position/rounding the Monetary widget needs, and the M2O setter rejects
        # a hand-built dict.
        if target.currency:
            defaults["currency"] = target.currency

        if credit_id:
            # Applying a credit document (Credit Note / Debit Note)
            credit = await get_model("FinancialDocument").filter(id=credit_id).first()
            if credit:
                await credit.fetch_related("currency", "contact")
                defaults["credit_document"] = credit_id
                defaults["credit_number"] = credit.number or ""
                available = float(credit.total_due)
                # `credit_available` is a Monetary field (currency_field="currency") — give
                # it the NUMBER and let the widget format it. Assigning a pre-formatted
                # string lands a str in a numeric field (it fails float conversion when the
                # wizard is materialized) and re-implements the widget's own formatting.
                defaults["credit_available"] = available

                # Default amount is the minimum of due and available
                max_apply = min(target.total_due, available)
                defaults["amount"] = float(max_apply)

        elif payment_id:
            # Applying an unallocated payment
            payment = (
                await get_model("Payment")
                .filter(id=payment_id)
                .prefetch_related("entry", "entry__lines", "entry__lines__account")
                .first()
            )
            if payment:
                await payment.fetch_related("currency", "company")
                defaults["payment"] = payment_id
                defaults["credit_number"] = payment.number or ""

                # What is still unallocated, in the TARGET's currency — the one answer
                # (Payment.unallocated_amount) that confirming checks against too. It used to sum
                # the control lines' residuals, which are in the COMPANY's currency, and read
                # them as the payment's: a 0.50 EUR receipt in a dinar company offered 0.206.
                unallocated_target_currency = await payment.unallocated_amount(in_currency=target.currency)
                defaults["credit_available"] = float(unallocated_target_currency)

                # Default amount is the minimum of due and unallocated (both now in target currency)
                max_apply = min(target.total_due, unallocated_target_currency)
                defaults["amount"] = float(max_apply)

        return defaults

    @Model.validate("amount")
    async def validate_amount(self):
        """Validate the amount to apply."""
        if self.amount is not None and self.amount <= 0:
            raise UserError("Amount to apply must be greater than zero.")

    async def action_confirm(self):
        """
        Apply the credit/payment to the target document.
        Creates reconciliation entries.
        """
        if not self.target_document:
            raise UserError("Target document must be selected.")

        if not self.credit_document and not self.payment:
            raise UserError("Either a credit document or payment must be selected.")

        if not self.amount or self.amount <= 0:
            raise UserError("Amount must be greater than zero.")

        await self.fetch_related(
            "target_document",
            "target_document__contact",
            "target_document__company",
            "target_document__currency",
            "target_document__journal",
            "credit_document",
            "credit_document__contact",
            "credit_document__currency",
            "credit_document__journal",
            "payment",
            "payment__contact",
            "payment__currency",
            "payment__journal",
        )

        target = self.target_document
        await target.fetch_related("contact", "currency", "company", "journal")

        # Validate target is posted
        if target.state != "Posted":
            raise UserError("Target document must be posted.")

        if self.payment:
            # Applying an unallocated payment. The reconciliation itself lives on
            # Payment.apply_to_document — this wizard is the manual entry point to it, and
            # the automatic allocation of a sales-order prepayment is another, so neither
            # carries its own copy of the matching logic.
            payment = self.payment
            await payment.fetch_related("contact", "currency", "journal", "company")

            if payment.state != "Posted":
                raise UserError("Payment must be posted.")
            if target.contact.id != payment.contact.id:
                raise UserError("Payment and document must belong to the same contact.")

            rounding = target.currency.rounding if target.currency else 0.01
            if self.amount > (target.total_due) + rounding:
                raise UserError(t("Amount ({amount}) exceeds amount due on target document ({total_due}).", amount=self.amount, total_due=target.total_due))

            available = await payment.unallocated_amount(in_currency=target.currency)
            if self.amount > available + rounding:
                raise UserError(
                    t("Amount ({amount}) exceeds unallocated payment amount ({unallocated} in document currency).", amount=self.amount, unallocated=format_monetary(available, target.currency, locale=await ambient_number_locale()))
                )

            await payment.apply_to_document(target, amount=self.amount)

        else:
            # Applying a credit document (Credit Note / Debit Note)
            credit = self.credit_document
            await credit.fetch_related("contact", "currency", "company", "journal")

            if credit.state != "Posted":
                raise UserError("Credit document must be posted.")

            # Validate same contact
            if target.contact.id != credit.contact.id:
                raise UserError("Both documents must belong to the same contact.")

            # Validate amount doesn't exceed limits
            rounding = target.currency.rounding if target.currency else 0.01

            if self.amount > (target.total_due) + rounding:
                raise UserError(t("Amount ({amount}) exceeds amount due on target document ({total_due}).", amount=self.amount, total_due=target.total_due))

            if self.amount > (credit.total_due) + rounding:
                raise UserError(t("Amount ({amount}) exceeds available credit ({total_due}).", amount=self.amount, total_due=credit.total_due))

            Payment = get_model("Payment")

            # Generate a reference for this credit application
            reference = f"Credit Application: {credit.number} → {target.number}"

            # Create payment record for the credit application. It is denominated in the
            # target's currency, so it carries the target's own rate — not a parity 1.0.
            payment_type, partner_type = target.settling_payment_side()
            payment = await Payment.create(
                type=payment_type,
                partner_type=partner_type,
                date=await company_today(),
                contact=target.contact.id,
                journal=target.journal.id,
                company=target.company.id,
                total_amount=self.amount,
                currency=self.currency.id if self.currency else None,
                exchange_rate=float(target.exchange_rate or 1.0),
                state="Posted",
                financial_document=target.id,
                memo=self.memo or reference,
            )

            # Numbered from the journal's series like every other payment. It used to
            # carry a reference built from the two documents, which is not unique: the
            # same credit applied to the same invoice twice — two partial applications —
            # produced the same value a second time. What that reference said is already
            # on the memo, where repeating it is fine.
            await payment.assign_number("number")

            # Create journal entry for the credit application (needs to exist before reconciliation)
            (
                _entry,
                target_bridge_line,
                credit_bridge_line,
                target_company_amount,
                credit_company_amount,
            ) = await self._create_credit_application_entry(payment, target, credit)

            # Both documents reconcile against THE APPLICATION ENTRY, not against each
            # other. Matching the two documents directly and *also* posting this entry
            # counted the application twice: the entry's own receivable lines stayed
            # unmatched, so a $200 application left $400 of residual behind that surfaced
            # as phantom available credit on the contact — and the payment history row had
            # no payment behind it, so "View Payment" reported that none existed.
            # Going through the entry keeps each side matched to the account it actually
            # moves, so a credit note and an invoice on different receivable accounts
            # reconcile within their own account rather than across two.
            # Each side clears what it carries in COMPANY currency — its own valuation.
            target_recons = await self._reconcile_document(target, target_bridge_line, target_company_amount)
            credit_recons = await self._reconcile_document(credit, credit_bridge_line, credit_company_amount)
            # Each document settled in its own currency may still hold a few fils/cents in the
            # company's: a realised exchange difference, booked so its control line closes.
            Reconciliation = get_model("Reconciliation")
            for document, recons in ((target, target_recons), (credit, credit_recons)):
                if recons:
                    await Reconciliation.close_exchange_residue(document, recons, await company_today(document.company_id))

            # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
            # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
            # persists both on its own. Recomputing by hand here dates from a time when that
            # chain stopped one model short; it does not any more.

        return {"type": "close", "reload": True}

    async def _create_credit_application_entry(self, payment, target, credit):
        """
        Create journal entry for the credit application.
        This moves amounts between AR/AP accounts.

        Returns `(entry, target_line, credit_line, target_company_amount,
        credit_company_amount)`.

        Each side is valued at ITS OWN document's rate, because that is what each control
        account carries: a 100 EUR invoice booked at 1.20 sits on Receivable as 120, a
        100 EUR credit note booked at 1.10 as 110. Valuing both at one figure (it used to
        be the document-currency number itself, posted as if it were company currency)
        left both documents part-open and the receivable short. The gap between the two
        valuations is the realized exchange difference, and it is booked in this same
        entry — which is what makes it balance — on the currency_exchange_* roles.
        """
        await target.journal.fetch_related("default_account")
        await credit.journal.fetch_related("default_account")
        await target.company.fetch_related("currency")
        await target.fetch_related("currency")
        await credit.fetch_related("currency")

        target_account = target.journal.default_account
        credit_account = credit.journal.default_account

        company_currency = target.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01
        application_date = await company_today()

        # `self.amount` is in the TARGET's currency (the wizard's currency is the target's).
        target_amount = float(self.amount)
        target_currency_id = target.currency.id if target.currency else None
        credit_currency_id = credit.currency.id if credit.currency else None
        if credit_currency_id and target_currency_id and credit_currency_id != target_currency_id:
            credit_amount = await get_model("CurrencyRate").convert(
                target_amount, target_currency_id, credit_currency_id, target.company.id, application_date
            )
        else:
            credit_amount = target_amount

        # What the application clears off each document — closing one clears exactly what it
        # still carries (Reconciliation.clearance, shared by every settlement path); the
        # rounding leftover then shows up as the imbalance below, booked as exchange.
        Reconciliation = get_model("Reconciliation")
        target_company_amount = await Reconciliation.clearance(
            target, target_amount, float(target.exchange_rate or 1.0), company_rounding
        )
        credit_company_amount = await Reconciliation.clearance(
            credit, credit_amount, float(credit.exchange_rate or 1.0), company_rounding
        )

        # Create journal entry — the credit application moves amounts between AR/AP accounts
        # in the general ledger, a cross-domain write the invoicing user has no access to.
        # Trusted side-effect of the wizard; elevate the GL writes.
        with elevate():
            entry = await get_model("JournalEntry").create(
                # NO number. `JournalEntry` states the rule itself — "an entry number is
                # unique within its company; unposted entries carry NULL" — and this entry is
                # created Draft, so it has not earned one. It used to be stamped with
                # `payment.number`, which broke that twice over: `assign_number` returns early
                # when the field is already set, so the entry could never take a number from
                # its own journal series; and one number then lived in two tables, each with
                # its own unique constraint on it. That is now the rule everywhere — nothing
                # copies a number into another table — and this was the first place to keep
                # it. The payment is linked by the memo, the reference below, and the
                # reconciliation.
                date=application_date,
                journal=target.journal.id,
                company=target.company.id,
                state="Draft",
                reference=self.memo or f"Credit application: {credit.number} to {target.number}",
                currency=self.currency.id if self.currency else None,
                company_currency=company_currency.id if company_currency else None,
            )

        # Each line faces one of the two documents, on that document's own receivable/
        # payable account, on the side opposite to it, in its currency and at its rate —
        # which is what lets the caller reconcile each document against its own line.
        if target.type in ["Customer Invoice", "Debit Note"]:
            # Applying credit note to customer invoice
            credit_side = {
                "entry": entry.id,
                "account": credit_account.id,
                "debit": credit_company_amount,
                "credit": 0.0,
                "label": f"Credit applied from {credit.number}",
                "contact": target.contact.id,
                "currency": credit_currency_id,
                "amount_currency": credit_amount,
            }
            target_side = {
                "entry": entry.id,
                "account": target_account.id,
                "debit": 0.0,
                "credit": target_company_amount,
                "label": f"Credit applied to {target.number}",
                "contact": target.contact.id,
                "currency": target_currency_id,
                "amount_currency": -target_amount,
            }
        else:
            # Applying debit note to vendor bill
            target_side = {
                "entry": entry.id,
                "account": target_account.id,
                "debit": target_company_amount,
                "credit": 0.0,
                "label": f"Debit applied to {target.number}",
                "contact": target.contact.id,
                "currency": target_currency_id,
                "amount_currency": target_amount,
            }
            credit_side = {
                "entry": entry.id,
                "account": credit_account.id,
                "debit": 0.0,
                "credit": credit_company_amount,
                "label": f"Debit applied from {credit.number}",
                "contact": target.contact.id,
                "currency": credit_currency_id,
                "amount_currency": -credit_amount,
            }

        line_vals = [target_side, credit_side]
        # Debits minus credits of the two valuations. Read as an inbound settlement: an
        # excess of debit means the application realized more than it cleared — a gain,
        # credited — and an excess of credit a loss, debited. Either way the P&L leg is
        # exactly what balances the entry.
        imbalance = round_float(
            (target_side["debit"] + credit_side["debit"]) - (target_side["credit"] + credit_side["credit"]),
            rounding=company_rounding,
        )
        if not is_zero(imbalance, rounding=company_rounding):
            Reconciliation = get_model("Reconciliation")
            line_vals.append(
                await Reconciliation.exchange_gain_loss_line(
                    entry.id,
                    imbalance,
                    True,
                    target.company.id,
                    target.contact.id,
                    f"{credit.number} to {target.number}",
                )
            )

        with elevate():
            created = await get_model("JournalEntryLine").create(line_vals)
            await entry.post()

        payment.entry = entry
        await payment.save()

        return entry, created[0], created[1], target_company_amount, credit_company_amount

    async def _reconcile_document(self, document, bridge_line, amount):
        """Match `document`'s receivable/payable lines against one line of the credit-
        application entry, up to `amount` — in COMPANY currency, the unit residuals are in.

        The two always sit on the same account and on opposite sides — the entry is built
        that way — so the pairing here only has to decide which of the two is the debit.
        """
        Reconciliation = get_model("Reconciliation")
        await document.fetch_related("entry", "entry__lines", "entry__lines__account", "currency")
        await bridge_line.fetch_related("account")

        if not bridge_line.account.reconcile:
            raise UserError(
                t(
                    "Reconciliation is turned off on account {account}, so credits cannot be applied to it.",
                    account=bridge_line.account.display_name,
                )
            )

        recv_types = ("Receivable", "Payable")
        # Only the document's lines on the bridge line's own account, on the other side.
        bridge_is_debit = (bridge_line.debit - bridge_line.credit) > 0
        doc_lines = [
            l
            for l in (document.entry.lines or [])
            if l.account
            and l.account.type in recv_types
            and l.account_id == bridge_line.account_id
            and ((l.debit - l.credit) > 0) != bridge_is_debit
        ]

        # Tracked in-hand rather than re-read: every reconciliation below consumes part of
        # the same bridge line, so a document with several receivable lines must not spend
        # the line's opening residual more than once.
        bridge_residual = abs(bridge_line.amount_residual)

        remaining = amount
        made = []
        for doc_line in doc_lines:
            if remaining <= 0 or bridge_residual <= 0:
                break
            reconcile_amount = min(remaining, abs(doc_line.amount_residual), bridge_residual)
            if reconcile_amount <= 0:
                continue
            # Positive balance = debit side.
            doc_balance = doc_line.debit - doc_line.credit
            d_line, c_line = (doc_line, bridge_line) if doc_balance >= 0 else (bridge_line, doc_line)
            # Reconciliation is a cross-domain write the invoicing user has no access to —
            # a trusted side-effect of applying the credit; elevate it.
            with elevate():
                made += await Reconciliation.create(
                    debit_line=d_line.id,
                    credit_line=c_line.id,
                    amount=reconcile_amount,
                    currency=document.currency.id if document.currency else None,
                    exchange_rate=float(document.exchange_rate or 1.0),
                    date=await company_today(),
                )
            remaining -= reconcile_amount
            bridge_residual -= reconcile_amount
        # What each match settled in the document's own currency, adding up to the line.
        await Reconciliation.share_out_foreign(made, document)
        return made
