# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import is_zero, money_is_zero, round_float
from datetime import date


class BatchPaymentWizard(Model):
    """
    Transient wizard for settling several posted documents of a single contact with
    one payment.

    Handles the everyday "the customer sent one cheque for these five invoices" (and
    the mirror "pay these vendor bills together") case. Credit notes selected alongside
    invoices for the same contact are netted first, so the cash amount defaults to the
    net owed. Allocation is oldest-due-first across the whole selection.

    Scope is deliberately the company-currency case: foreign-currency documents carry
    per-document exchange gain/loss that must be booked per document, so those are
    settled one at a time via Record Payment on the document. Per-document write-off is
    likewise a single-document concern (available on Record Payment); here any shortfall
    simply leaves the oldest documents partly open and any overpayment lands as
    on-account credit for the contact.
    """

    _transient = True
    _verbose_name = "Register Payment"

    # Display (readonly) — populated from the selection
    payment_direction = Char(max_length=64, description="Direction", readonly=True)
    net_due = Monetary(description="Net Due", readonly=True, currency_field="currency")

    currency = ManyToOne(
        "Currency",
        related_name="batch_payment_wizards",
        description="Currency",
        on_delete="SET NULL",
    )

    # Editable per-document allocation grid.
    lines = OneToMany("BatchPaymentLine", related_name="wizard", description="Documents")

    # Payment fields
    amount = Monetary(
        description="Payment Amount",
        readonly=True,
        currency_field="currency",
        calculate="compute_amount",
        store=False,
        hint="Cash to move now — the sum of the allocations, net of any credit applied.",
    )
    date = Date(
        description="Payment Date",
        required=True,
        default=lambda self: company_today(),
    )
    journal = ManyToOne(
        "Journal",
        related_name="batch_payment_wizards",
        description="Payment Method",
        required=True,
        on_delete="SET NULL",
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    memo = Char(max_length=255, description="Memo")

    @Model.calculate("lines", "lines__allocation", "lines__reduces")
    async def compute_amount(self):
        """Cash to move = allocations on the owed documents minus credit being applied."""
        for record in self:
            total = 0.0
            for line in record.lines or []:
                alloc = line.allocation
                total += -alloc if line.reduces else alloc
            record.amount = total

    async def analyze(cls, active_ids):
        """
        Validate a selection of documents and return the facts needed to build a batch
        payment, or raise a UserError explaining why the selection can't be settled
        together. Shared by the trigger (pre-open validation), the wizard defaults and
        the confirm step so the rules live in exactly one place.
        """
        if not active_ids:
            raise UserError("Select at least one posted invoice or bill.")

        FinancialDocument = get_model("FinancialDocument")
        docs = (
            await FinancialDocument.filter(id__in=list(active_ids))
            .prefetch_related(
                "contact",
                "company",
                "company__currency",
                "currency",
                "entry",
                "entry__lines",
                "entry__lines__account",
            )
            .all()
        )
        if not docs:
            raise UserError("No documents found for the selection.")

        if any(d.state != "Posted" for d in docs):
            raise UserError("All selected documents must be posted — draft or cancelled documents can't be paid.")

        contact_ids = {d.contact.id for d in docs if d.contact}
        if len(contact_ids) != 1:
            raise UserError(
                "Select documents for a single contact — a payment settles one customer or vendor at a time."
            )

        company_ids = {d.company.id for d in docs if d.company}
        if len(company_ids) != 1:
            raise UserError("Select documents from a single company.")

        company = docs[0].company
        await company.fetch_related("currency")
        company_currency = company.currency

        for d in docs:
            if d.currency and company_currency and d.currency.id != company_currency.id:
                raise UserError(
                    t(
                        "{number} is in a foreign currency. Use Record Payment on the individual "
                        "document to settle foreign-currency documents.",
                        number=d.number,
                    )
                )

        # Collect the open receivable/payable lines across every document.
        ar_ap_lines = []
        for d in docs:
            if not d.entry:
                raise UserError(t("{number} has no journal entry and can't be settled.", number=d.number))
            for line in d.entry.lines or []:
                if line.account and line.account.type in ("Receivable", "Payable"):
                    ar_ap_lines.append((d, line))

        if not ar_ap_lines:
            raise UserError("The selected documents have no open receivable/payable lines.")

        account_ids = {line.account.id for (_, line) in ar_ap_lines}
        if len(account_ids) != 1:
            raise UserError(
                "The selected documents post to different receivable/payable accounts and can't be settled together."
            )
        shared_account_id = next(iter(account_ids))

        rounding = company_currency.rounding if company_currency else 0.01

        # amount_residual is signed and in company currency (== document currency here):
        # positive for amounts owed to us (invoices/debit notes), negative for amounts we
        # owe or that reduce the balance (credit notes / vendor bills).
        per_doc = {}
        for (d, line) in ar_ap_lines:
            per_doc[d.id] = per_doc.get(d.id, 0.0) + line.amount_residual

        if all(is_zero(v, rounding=rounding) for v in per_doc.values()):
            raise UserError("The selected documents are already fully paid.")

        net = sum(per_doc.values())
        if is_zero(net, rounding=rounding):
            raise UserError(
                "Nothing to pay — the selected documents already net to zero. "
                "Use Apply Credit to allocate the remaining credit."
            )

        payment_type = "Receive" if net > 0 else "Send"
        contact = docs[0].contact

        return {
            "docs": docs,
            "doc_ids": [d.id for d in docs],
            "contact_id": contact.id,
            "contact_name": contact.display_name if contact else "",
            "company": company,
            "currency": company_currency,
            "shared_account_id": shared_account_id,
            "payment_type": payment_type,
            "net": abs(net),
            # Signed open amount per document (company currency): positive = owed to us.
            "open_by_doc": per_doc,
        }

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        active_ids = context.get("active_ids")
        if not active_ids:
            active_id = context.get("active_id")
            active_ids = [active_id] if active_id else None
        if not active_ids:
            return defaults

        info = await cls.analyze(active_ids)

        defaults["currency"] = info["currency"]
        defaults["net_due"] = info["net"]

        if info["payment_type"] == "Receive":
            defaults["payment_direction"] = t("Receive from {contact}", contact=info["contact_name"])
        else:
            defaults["payment_direction"] = t("Pay {contact}", contact=info["contact_name"])

        # One editable grid row per document. `open`/`allocation` are shown as positive
        # magnitudes; `reduces` flags a document that offsets the payment (a credit note
        # in a Receive batch), so the header amount nets it out.
        is_receive = info["payment_type"] == "Receive"
        BatchPaymentLine = get_model("BatchPaymentLine")
        wiz_lines = []
        for d in info["docs"]:
            open_signed = info["open_by_doc"].get(d.id, 0.0)
            magnitude = abs(open_signed)
            reduces = (open_signed > 0) != is_receive
            wiz_lines.append(
                await BatchPaymentLine.new(
                    {
                        # The record, not its id: an unsaved grid row is never re-queried,
                        # so an id has no label or columns — and the row's currency is read
                        # through it.
                        "financial_document": d,
                        "document_number": d.number or "",
                        "due_date": d.due_date,
                        "open_amount": magnitude,
                        "allocation": magnitude,
                        "reduces": reduces,
                    },
                    init_mode=False,
                    _skip_defaults=True,
                )
            )
        defaults["lines"] = wiz_lines

        # The company's Bank/Cash journal — the same answer the Payment form gives.
        await get_model("Journal").apply_defaults(
            defaults, {"journal": ["Bank", "Cash"]}, company_id=info["company"].id
        )

        return defaults

    async def action_confirm(self):
        ctx = self.ctx
        active_ids = ctx.get("active_ids")
        if not active_ids:
            active_id = ctx.get("active_id")
            active_ids = [active_id] if active_id else None

        # Re-validate against live state — the documents may have changed since the
        # wizard opened.
        info = await type(self).analyze(active_ids)

        await self.fetch_related("journal", "journal__numbering_sequence", "journal__default_account", "lines")
        journal = self.journal
        if not journal:
            raise UserError("Select a payment method.")
        if not journal.numbering_sequence:
            raise UserError("The payment method's journal has no numbering sequence configured.")

        company = info["company"]
        company_currency = info["currency"]
        payment_type = info["payment_type"]
        docs = info["docs"]
        company_rounding = company_currency.rounding if company_currency else 0.01

        # Read the per-document allocations from the grid, capped at each document's open
        # amount, and derive the cash to move (owed allocations minus credit applied).
        open_by_doc = {d_id: abs(v) for d_id, v in info["open_by_doc"].items()}
        alloc_by_doc = {}
        cash = 0.0
        for line in self.lines or []:
            await line.fetch_related("financial_document")
            if not line.financial_document:
                continue
            doc_id = line.financial_document.id
            alloc = round_float(line.allocation, rounding=company_rounding)
            if alloc <= 0:
                continue
            if alloc > open_by_doc.get(doc_id, 0.0) + company_rounding:
                raise UserError(
                    t(
                        "Can't allocate {alloc} to {number} — only {open} is open.",
                        alloc=format_monetary(alloc, company_currency, locale=await ambient_number_locale()),
                        number=line.document_number or "",
                        open=format_monetary(open_by_doc.get(doc_id, 0.0), company_currency, locale=await ambient_number_locale()),
                    )
                )
            alloc_by_doc[doc_id] = alloc_by_doc.get(doc_id, 0.0) + alloc
            cash += -alloc if line.reduces else alloc

        cash = round_float(cash, rounding=company_rounding)
        if cash <= 0:
            raise UserError(
                "Enter an amount to collect on at least one document (credit applied can't exceed the invoices)."
            )
        amount = cash

        # Cash side lands in the in-transit Outstanding account first when the company
        # uses the outstanding-funds (bank reconciliation) flow; otherwise straight to Bank.
        use_outstanding = bool(await get_app_config("use_outstanding_accounts", company.id))
        if use_outstanding:
            cash_account = await journal.resolve_outstanding_account(payment_type)
        else:
            cash_account = journal.default_account
        if not cash_account:
            raise UserError("The payment method must have a default account configured.")

        Account = get_model("Account")
        shared_account = await Account.filter(id=info["shared_account_id"]).first()

        # Create the payment. The invoice/bill links are traced through the journal-entry
        # reconciliations (as for every payment), so there is no single-document FK to set.
        Payment = get_model("Payment")
        payment = await Payment.create(
            date=self.date,
            type=payment_type,
            # The partner is whoever owns the shared control account — a net refund to a
            # customer is a Send that still settles on Receivable.
            partner_type="Customer" if shared_account.type == "Receivable" else "Vendor",
            contact=info["contact_id"],
            journal=journal.id,
            company=company.id,
            total_amount=amount,
            currency=company_currency.id if company_currency else None,
            exchange_rate=1.0,
            state="Posted",
            memo=self.memo,
        )

        # Created already posted, so `post()` never runs — take the number here, exactly
        # as posting would. It must not be minted separately: numbering derives from the
        # journal's existing payments, and a second source drifts from them. The entry
        # then carries the payment's reference, as it does on every other payment path.
        await payment.assign_number("number")
        number = payment.number

        # Build the payment's journal entry: cash leg + the control-account leg on the
        # exact receivable/payable account the documents use, so reconciliation clears.
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        # Batch payment posts the general ledger — models the invoicing user has read-only
        # access to. Trusted cross-domain write of the confirm action; elevate the GL writes.
        with elevate():
            entry = await JournalEntry.create(
                # NO number — the entry takes its own from its journal's series when it
                # posts. The payment is named on the reference and linked by `entry`.
                date=self.date,
                journal=journal.id,
                state="Draft",
                reference=self.memo or f"Payment {number}",
                currency=company_currency.id if company_currency else None,
            )
        label = self.memo or f"Payment {number}"
        if payment_type == "Receive":
            lines = [
                {"entry": entry.id, "account": cash_account.id, "debit": amount, "credit": 0.0,
                 "label": label, "contact": None},
                {"entry": entry.id, "account": shared_account.id, "debit": 0.0, "credit": amount,
                 "label": label, "contact": info["contact_id"]},
            ]
        else:
            lines = [
                {"entry": entry.id, "account": shared_account.id, "debit": amount, "credit": 0.0,
                 "label": label, "contact": info["contact_id"]},
                {"entry": entry.id, "account": cash_account.id, "debit": 0.0, "credit": amount,
                 "label": label, "contact": None},
            ]
        with elevate():
            await JournalEntryLine.create(lines)
            await entry.post()
        payment.entry = entry
        await payment.save()

        settled_docs = [d for d in docs if d.id in alloc_by_doc]
        # Matching the payment to the documents is a ledger posting too (Reconciliation is
        # bookkeeper-only), done on the confirm's authority as the single-document dialog does.
        with elevate():
            await self._reconcile(payment, settled_docs, alloc_by_doc, info["shared_account_id"], company_currency, company_rounding)

        # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
        # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
        # persists both on its own. Recomputing by hand here dates from a time when that
        # chain stopped one model short; it does not any more.

        return {
            "type": "close",
            "reload": True,
            "notify": t_plural(
                "Payment {number} recorded against {count} document.",
                "Payment {number} recorded against {count} documents.",
                number=number,
                count=len(settled_docs),
            ),
        }

    async def _reconcile(self, payment, docs, alloc_by_doc, account_id, currency, rounding):
        """
        Match owed-to-us lines (invoices/debit notes — and the payment leg when paying a
        vendor) against reducing lines (credit notes/vendor bills — and the payment leg
        when receiving), oldest-due-first, bounded by each document's allocation. The
        owed allocations equal the credit applied plus the cash, so the match balances.
        """
        Reconciliation = get_model("Reconciliation")

        await payment.fetch_related("entry", "entry__lines", "entry__lines__account")

        def on_account(line):
            return line.account and line.account.id == account_id

        def balance(line):
            return line.debit - line.credit

        def residual(line):
            return abs(line.amount_residual) if line.amount_residual else abs(balance(line))

        # Local per-line budgets. A document's allocation is spread over its own AR/AP
        # lines oldest-first (installment terms produce several); the payment leg gets the
        # full cash. amount_residual only recomputes in the DB, so track budgets locally.
        remaining = {}
        all_lines = []
        for d in docs:
            await d.fetch_related("entry", "entry__lines", "entry__lines__account")
            doc_lines = sorted(
                [l for l in (d.entry.lines or []) if on_account(l)],
                key=lambda l: l.due_date or date.max,
            )
            budget = alloc_by_doc.get(d.id, 0.0)
            for l in doc_lines:
                all_lines.append(l)
                take = min(residual(l), budget)
                remaining[l.id] = max(take, 0.0)
                budget = max(budget - take, 0.0)

        for l in (payment.entry.lines or []):
            if on_account(l):
                all_lines.append(l)
                remaining[l.id] = residual(l)

        debit_lines = sorted([l for l in all_lines if balance(l) > 0], key=lambda l: l.due_date or date.max)
        credit_lines = sorted([l for l in all_lines if balance(l) < 0], key=lambda l: l.due_date or date.max)

        for d_line in debit_lines:
            for c_line in credit_lines:
                if remaining[d_line.id] <= 0:
                    break
                if remaining[c_line.id] <= 0:
                    continue
                match = round_float(min(remaining[d_line.id], remaining[c_line.id]), rounding=rounding)
                if match <= 0:
                    continue
                await Reconciliation.create(
                    debit_line=d_line.id,
                    credit_line=c_line.id,
                    amount=match,
                    currency=currency.id if currency else None,
                    exchange_rate=1.0,
                    date=self.date,
                )
                remaining[d_line.id] -= match
                remaining[c_line.id] -= match


class BatchPaymentLine(Model):
    """One editable row of the batch-payment grid — an in-memory carrier, never persisted."""

    _transient = True
    _verbose_name = "Payment Allocation"

    wizard = ManyToOne(
        "BatchPaymentWizard",
        related_name="lines",
        description="Wizard",
        on_delete="CASCADE",
    )
    financial_document = ManyToOne(
        "FinancialDocument",
        related_name="batch_payment_lines",
        description="Document",
        on_delete="CASCADE",
        required=True,
    )
    document_number = Char(max_length=255, description="Document", readonly=True)
    due_date = Date(description="Due Date", readonly=True)
    open_amount = Monetary(description="Open", readonly=True, currency_field="currency")
    allocation = Monetary(description="Allocation", currency_field="currency")
    # True when this document offsets the payment (a credit note in a Receive batch) —
    # its allocation reduces the cash rather than adding to it.
    reduces = Boolean(default=False)
    # The document's currency — which the wizard has already required to be the company's,
    # so every row of a batch is in the same one. Derived from the document the row is built
    # from, so it arrives with the row on first draw.
    currency = ManyToOne(
        "Currency",
        related_name="batch_payment_lines",
        description="Currency",
        related_field="financial_document__currency",
        store=False,
        on_delete="SET NULL",
    )

    @Model.ui_effect("allocation")
    async def check_allocation(self):
        """Reject allocating more than the document's open amount (grid fires this on cell edit)."""
        await self.fetch_related("currency")
        excess = self.allocation - self.open_amount
        if excess > 0 and not money_is_zero(excess, self.currency):
            raise ValidationError(
                t(
                    "You can allocate at most {open} to {number}.",
                    open=format_monetary(self.open_amount, self.currency, locale=await ambient_number_locale()),
                    number=self.document_number or "this document",
                )
            )
