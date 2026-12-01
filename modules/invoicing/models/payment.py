# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float
from fullfinity.engine.action_builder import get_action

from ._exchange_rate import apply_create_rate, apply_write_rate


def _natural_partner_type(payment_type):
    """The partner a payment of `payment_type` is with when nothing says otherwise: money
    in comes from a customer, money out goes to a vendor."""
    return "Vendor" if payment_type == "Send" else "Customer"


class Payment(Model):
    _verbose_name = "Payment"
    # A payment reference is unique within its company, for the same reason as an invoice
    # number. Unposted payments carry NULL.
    _unique_together = [("company", "number")]
    # A payment is numbered from its JOURNAL's series when it posts, within the company.
    # A payment numbers from the PAYMENT series, not from its journal's. Its journal's
    # series numbers that book's ENTRIES (`bank_journal_seq` and its siblings all declare
    # `model: JournalEntry`) — borrowing it put payment numbers and entry numbers in one
    # run, which is how a payment and an entry raised in the same journal both derived
    # "…-0001" and the second one to be written violated the entry's unique constraint.
    # Three kinds of thing, three kinds of series: documents number by document type,
    # payments from here, entries from their journal.
    #
    # Scope is the company because that is what the unique constraint above is keyed on.
    # `assign` because an unposted payment must not spend a number.
    _numbering = {
        "number": {
            "when": "assign",
            "sequence": "payment_seq",
            "date": "date",
        },
    }
    _track = True
    _controlled_edits = [{"exclusions": ["state", "entry"], "condition": "Q(state__in=['Posted', 'Cancelled'])"}]
    _collaborate = True
    _follow_fields = ["contact"]

    number = Char(
        max_length=50,
        description="Payment Reference",
        clone=False,
        # EMPTY until posted — see FinancialDocument.number for why a placeholder makes a
        # unique constraint impossible. Assigned in `post()` from the journal's sequence,
        # and journals belong to a company.,
        searchable=True,
    )
    type = Selection(
        choices=["Receive", "Send"],
        description="Payment Type",
        required=True,
        default="Receive",
        max_length=20,
        hint="Receive = money coming in, Send = money going out",
    )
    # WHO the payment is with — which decides the control account it settles on, a
    # question the direction cannot answer: a refund paid to a customer is a Send that
    # belongs on Receivable (it settles their credit note), and a refund received from a
    # vendor is a Receive that belongs on Payable. Deriving the account from `type` booked
    # both on the wrong ledger, where nothing they were meant to settle could reach them.
    # The usual pairing (Receive → Customer, Send → Vendor) unless the caller names the
    # partner (a refund to a customer), on every way a payment is raised; changing the
    # direction derives it again.
    partner_type = Selection(
        choices=["Customer", "Vendor"],
        description="Partner Type",
        required=True,
        hint="Customer settles on Receivable, Vendor on Payable — a refund to a customer is a Send with partner Customer",
        calculate="compute_partner_type",
        store=True,
        readonly=False,
    )
    date = Date(
        description="Payment Date",
        required=True,
        default=lambda self: company_today(),
    )
    contact = ManyToOne(
        "Contact",
        related_name="payments",
        required=True,
        description="Contact",
        on_delete="RESTRICT",
        searchable=True,
    )
    journal = ManyToOne(
        "Journal",
        related_name="payments",
        required=True,
        description="Journal",
        on_delete="RESTRICT",
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    company = ManyToOne(
        "Company",
        related_name="payments",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    total_amount = Monetary(
        description="Total Payment Amount",
        required=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payments",
        description="Currency",
        on_delete="SET NULL",
        default=lambda self: self._default_currency(),
    )
    exchange_rate = Float(
        description="Exchange Rate",
        default=1.0,
        precision=10,
        hint="Rate at payment date: 1 unit of payment currency = X units of company currency",
    )
    entry = ManyToOne(
        "JournalEntry",
        related_name="payments",
        description="Journal Entry",
        on_delete="SET NULL",
        clone=False,
    )
    state = Selection(
        choices=["Draft", "Posted", "Cancelled"],
        description="Payment State",
        default="Draft",
        max_length=20,
        clone=False,
    )
    memo = Char(
        max_length=255,
        description="Memo",
        searchable=True,
    )
    invoices_count = Integer(
        description="Invoices Count",
        calculate="get_invoices_count",
        store=False,
    )

    @Model.calculate("entry", "entry__lines", "entry__lines__amount_residual")
    async def get_invoices_count(self):
        """Count reconciled documents by tracing through JEL reconciliations."""
        for record in self:
            if not record.entry:
                record.invoices_count = 0
                continue

            await record.fetch_related("entry__lines__account")
            pay_line_ids = [
                l.id for l in (record.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
            ]
            if not pay_line_ids:
                record.invoices_count = 0
                continue

            Reconciliation = get_model("Reconciliation")
            count = await Reconciliation.filter(
                Q(debit_line__in=pay_line_ids) | Q(credit_line__in=pay_line_ids)
            ).count()
            record.invoices_count = count

    @Model.calculate("type")
    async def compute_partner_type(self):
        """Follow the direction with the usual partner; a refund is then one change away."""
        for record in self:
            record.partner_type = _natural_partner_type(record.type)

    async def create(cls, records):
        # Same reason as on FinancialDocument: a payment created by the online-payment
        # flow, a batch wizard or the API never runs the form's ui_effect, and would
        # otherwise post its journal entry at a rate of 1.0.
        await apply_create_rate(records)
        return await super().create(records)

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        await apply_write_rate(cls, records, vals)
        return result

    @Model.ui_effect("currency", "date")
    async def update_exchange_rate(self):
        """Update exchange rate when currency or date changes."""
        if self.currency and self.date and self.company:
            await self.fetch_related("currency", "company", "company__currency")
            company_currency = self.company.currency
            if company_currency and self.currency.id != company_currency.id:
                CurrencyRate = get_model("CurrencyRate")
                self.exchange_rate = await CurrencyRate.get_rate(
                    self.currency.id, self.company.id, self.date, required=True
                )
            else:
                self.exchange_rate = 1.0

    async def control_account(self):
        """The receivable/payable account this payment settles on.

        A payment raised FOR one document settles on that document's own control account —
        the account its receivable/payable actually sits on, so the two always meet. A
        standalone payment settles on the partner's control account (Customer →
        Receivable, Vendor → Payable). Never on the direction alone; see `partner_type`.
        """
        await self.fetch_related("financial_document", "financial_document__journal",
                                 "financial_document__journal__default_account", "company")
        document = self.financial_document
        if document and document.journal and document.journal.default_account:
            return document.journal.default_account
        return await get_model("Journal").resolve_ar_ap_account(self.company.id, self.partner_type)

    async def _default_currency(self):
        """Company currency (or first available) — resolved at form-open so a new
        payment shows its currency immediately, even when the currency picker is
        hidden (single-currency mode). A payment created from an invoice overrides
        this with the document's own currency."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            if company.currency:
                return company.currency
        Currency = get_model("Currency")
        return await Currency.filter(name="USD").first() or await Currency.filter().first()

    async def get_display_name(self):
        for record in self:
            record.display_name = record.number or str(record.id)

    async def post(self):
        """
        Post the payment and create journal entry.

        Journal Entry structure:
        - Receive (Customer Payment): Debit Bank, Credit Receivable
        - Send (Vendor Payment): Debit Payable, Credit Bank
        """
        if self.state != "Draft":
            raise UserError("Only draft payments can be posted.")

        env = env_ctx.get()

        # Fetch required related fields
        await self.fetch_related(
            "journal",
            "journal__numbering_sequence",
            "journal__default_account",
            "journal__payment_debit_account",
            "journal__payment_credit_account",
            "company",
            "company__currency",
            "currency",
            "contact",
        )

        if not self.journal:
            raise UserError("Journal is required to post this payment.")

        if not self.journal.default_account:
            raise UserError("Journal must have a default account configured (Bank/Cash account).")

        # The number is earned at posting, from the field's own declaration — the payment
        # series, which ships with the module and needs no journal configuration.
        await self.assign_number("number")

        # Get currency rounding
        payment_rounding = self.currency.rounding if self.currency else 0.01
        company_currency = self.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01
        exchange_rate = self.exchange_rate or 1.0

        is_multi_currency = company_currency and self.currency and self.currency.id != company_currency.id

        # Round amounts
        payment_amount = round_float(self.total_amount, rounding=payment_rounding)
        company_amount = round_float(payment_amount * exchange_rate, rounding=company_rounding)

        # Resolve the two legs of the payment entry.
        #
        # Counterpart = the control account of the PARTNER (Customer → Receivable, Vendor
        # → Payable) — see `control_account`. This is the leg a later invoice/bill
        # reconciliation clears against, so a standalone payment sits as an on-account
        # credit/debit for the contact. The direction only decides the side.
        counterpart_account = await self.control_account()
        if not counterpart_account:
            raise UserError(
                "No Receivable/Payable account is configured. Set a default account on the "
                "Sales or Purchase journal."
            )

        # Cash side = the Bank/Cash GL account, unless the company uses the
        # outstanding-funds flow, in which case it lands in the in-transit
        # Outstanding account first (bank reconciliation later moves it to Bank).
        # A caller may force the in-transit account per-payment via ctx
        # (force_outstanding) for money that is genuinely in-transit regardless of the
        # company setting — e.g. an ACH debit that is submitted but not yet settled.
        use_outstanding = bool(self.ctx.get("force_outstanding")) or (
            await get_model("Configuration").use_outstanding_for(self.company.id)
        )
        if use_outstanding:
            cash_account = await self.journal.resolve_outstanding_account(self.type)
        else:
            cash_account = self.journal.default_account

        # Create journal entry
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        # Posting a payment writes the general ledger (JournalEntry + lines) — models the
        # invoicing user has read-only access to. The post action authorizes it; the GL it
        # produces is a trusted cross-domain write, so elevate the GL writes narrowly.
        with elevate():
            journal_entry = await JournalEntry.create(
                # NO number — the entry takes its own from its journal's series when it
                # posts. Stamping the payment's number here made one number live in two
                # tables under two unique constraints, and the entry could never earn one
                # of its own (`assign_number` returns early when the column is filled).
                # The payment is named on the reference below and linked by `entry`.
                date=self.date,
                journal=self.journal.id,
                state="Draft",
                reference=f"Payment {self.number}",
                currency=self.currency.id if self.currency else None,
            )

        # Create journal entry lines
        # Note: All lines must have the same fields for bulk_create
        lines = []
        payment_label = f"Payment {self.number}" if self.number else "Payment"
        if self.type == "Receive":
            # Money in: Debit cash side (Bank or Outstanding Receipts), Credit the
            # partner's control account.
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": cash_account.id,
                    "contact": None,  # Cash line has no contact
                    "label": payment_label,
                    "debit": company_amount,
                    "credit": 0.0,
                    "amount_currency": payment_amount if is_multi_currency else None,
                }
            )
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": counterpart_account.id,
                    "contact": self.contact.id,
                    "label": payment_label,
                    "debit": 0.0,
                    "credit": company_amount,
                    "amount_currency": -payment_amount if is_multi_currency else None,
                }
            )
        else:
            # Money out: Debit the partner's control account, Credit cash side (Bank or
            # Outstanding Payments).
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": counterpart_account.id,
                    "contact": self.contact.id,
                    "label": payment_label,
                    "debit": company_amount,
                    "credit": 0.0,
                    "amount_currency": payment_amount if is_multi_currency else None,
                }
            )
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": cash_account.id,
                    "contact": None,  # Cash line has no contact
                    "label": payment_label,
                    "debit": 0.0,
                    "credit": company_amount,
                    "amount_currency": -payment_amount if is_multi_currency else None,
                }
            )

        with elevate():
            await JournalEntryLine.create(lines)
            await journal_entry.post()

        # Mark payment as posted
        self.state = "Posted"
        self.entry = journal_entry
        await self.save()

    async def cancel(self):
        """
        Cancel the payment, undoing any reconciliations and reverting document state.
        """
        if self.state == "Cancelled":
            raise UserError("Payment is already cancelled.")

        # Delete all reconciliations involving this payment's JEL lines
        await self.fetch_related("entry", "entry__lines", "entry__lines__account")
        if self.entry:
            Reconciliation = get_model("Reconciliation")
            pay_line_ids = [
                l.id for l in (self.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
            ]
            if pay_line_ids:
                # Undoing reconciliations + reversing the GL are cross-domain writes the
                # invoicing user can't do by hand — trusted side-effects of cancelling the
                # payment, so elevate them. The lookup too: a billing user reads no
                # reconciliations, and finding them unelevated refused the cancel outright.
                with elevate():
                    recons = await Reconciliation.filter(
                        Q(debit_line__in=pay_line_ids) | Q(credit_line__in=pay_line_ids)
                    ).all()
                    for recon in recons:
                        await recon.unlink()

        # Cancel the associated journal entry if exists
        if self.entry:
            await self.fetch_related("entry")
            if self.entry.state == "Posted":
                with elevate():
                    await self.entry.cancel()

        self.state = "Cancelled"
        await self.save()

    async def delete(cls, records):
        """A payment that was ever posted holds its sequence's number; deleting it — reset to
        draft first, which is the only state a posted payment can be deleted in — would leave
        a gap in that numbering nobody could account for. It stays on file, cancelled."""
        for record in records:
            if record.number:
                raise UserError(t(
                    "{number} was posted once, so it cannot be deleted. Cancel it instead.",
                    number=record.number,
                ))
        return await super().delete(records)

    async def reset(self):
        """Reset the payment to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled payments can be reset.")
        self.state = "Draft"
        await self.save()

    async def unallocated_amount(self, in_currency=None, on_date=None) -> float:
        """How much of this payment is still unapplied, from its receivable/payable line's
        residual — converted into `in_currency` when given."""

        await self.fetch_related("entry", "entry__lines", "entry__lines__account", "currency")
        unallocated = 0.0
        control = []
        if self.entry:
            for line in self.entry.lines or []:
                if line.account and line.account.type in ("Receivable", "Payable"):
                    unallocated += abs(line.amount_residual)
                    control.append(line)
        rounding = self.currency.rounding if self.currency else 0.01

        # In the payment's own currency: its amount less what its matches settled in it
        # (`Reconciliation.amount_currency`). Undoing the booked rate on the company-currency
        # residual instead is a cent off whenever a company cent is worth more than half a
        # payment cent: a 46.95 receipt booked as 35.09 at 0.747472 read as 46.94 unapplied,
        # so Apply Payment applied 46.94 and stranded a cent of it.
        exact = await self._unallocated_in_own_currency(control, rounding) if control else None
        if exact is not None:
            unallocated = exact
        else:
            # `amount_residual` is in COMPANY currency; every caller reads this as an amount
            # in the payment's own currency. Undo the rate the entry was booked at.
            rate = float(self.exchange_rate or 1.0)
            if rate:
                unallocated = round_float(unallocated / rate, rounding=rounding)

        target_currency_id = in_currency.id if in_currency else None
        payment_currency_id = self.currency.id if self.currency else None
        if not target_currency_id or not payment_currency_id or target_currency_id == payment_currency_id:
            return unallocated

        await self.fetch_related("company")
        company_id = self.company.id if self.company else None
        if not company_id:
            return unallocated
        return await get_model("CurrencyRate").convert(
            unallocated, payment_currency_id, target_currency_id, company_id,
            self.date or on_date or await company_today(self.company_id),
        )

    async def _unallocated_in_own_currency(self, control, rounding):
        """What `control` (this payment's receivable/payable lines) has left unapplied in the
        payment's own currency, from what each match recorded settling — or None when a
        match did not record it in this currency (an older or manual match)."""
        foreign = sum(abs(float(line.amount_currency or 0.0)) for line in control)
        await self.fetch_related("company", "company__currency")
        company_currency = self.company.currency if self.company else None
        if not foreign or not company_currency or self.currency_id in (None, company_currency.id):
            return None  # in the company's own currency the residual already is the answer
        if all(not round_float(line.amount_residual, rounding=0.000001) for line in control):
            return 0.0
        ids = [line.id for line in control]
        with elevate():
            matches = await get_model("Reconciliation").filter(
                Q(debit_line__in=ids) | Q(credit_line__in=ids)
            ).all()
        applied = 0.0
        for match in matches:
            if match.amount_currency is None:
                return None
            if not match.amount_currency:
                continue  # an exchange-difference leg moves no money
            if match.currency_id != self.currency_id:
                return None
            applied += abs(float(match.amount_currency))
        return max(0.0, round_float(foreign - applied, rounding=rounding))

    async def apply_to_document(self, document, amount: float = None) -> float:
        """Apply this payment to `document`, reconciling their receivable/payable lines.

        The reconciliation engine behind "apply a credit": it lives on Payment rather than
        inside the wizard so the wizard, an automatic allocation and anything else that
        needs it all reconcile the same way instead of each growing its own copy.

        `amount` defaults to as much as fits — the smaller of what the document still owes
        and what this payment has left unapplied. Returns the amount actually applied (0.0
        when there is nothing to do, which is not an error).
        """

        await self.fetch_related("contact", "currency", "company", "entry", "entry__lines", "entry__lines__account")
        await document.fetch_related("contact", "currency", "company", "entry", "entry__lines", "entry__lines__account")

        if self.state != "Posted":
            raise UserError("Payment must be posted.")
        if document.state != "Posted":
            raise UserError("Target document must be posted.")
        if not self.contact or not document.contact or document.contact.id != self.contact.id:
            raise UserError("Payment and document must belong to the same contact.")

        rounding = document.currency.rounding if document.currency else 0.01
        available = await self.unallocated_amount(in_currency=document.currency)
        due = float(document.total_due)
        applicable = min(due, available)
        if amount is None:
            amount = applicable
        amount = min(float(amount), applicable)
        if amount <= rounding / 2:
            return 0.0

        # Two rates matter, and they are both quoted against the DOCUMENT's currency so the
        # subtraction below compares two valuations of the same foreign amount:
        #   * the rate the document itself was booked at, which its control account carries;
        #   * the rate that values it on the settlement date. For a payment in the document's
        #     own currency that is the payment's own booked rate -- anything else would put
        #     this adjustment out of step with the payment's own journal entry -- and across
        #     currencies it is the document currency's rate on the payment date.
        payment_currency_id = self.currency.id if self.currency else None
        target_currency_id = document.currency.id if document.currency else None
        company_id = (document.company.id if document.company else None) or (
            self.company.id if self.company else None
        )
        settlement_date = self.date or await company_today(self.company_id)
        # The day the money is MATCHED: the payment is valued at its own date's rate, but the
        # match and its exchange difference happen when it is applied. Dated back to the
        # payment, an application made after a month end rewrote a period whose revaluation
        # was already posted — the receivable at that month end no longer equalled its open
        # foreign amount at the month-end rate.
        applied_on = max(settlement_date, await company_today(self.company_id))
        document_rate = float(document.exchange_rate or 1.0)
        settlement_rate = float(self.exchange_rate or 1.0)
        # Cross rate between the two currencies, recorded on the Reconciliation itself.
        exchange_rate = 1.0
        if (
            payment_currency_id
            and target_currency_id
            and payment_currency_id != target_currency_id
            and company_id
        ):
            CurrencyRate = get_model("CurrencyRate")
            payment_rate = await CurrencyRate.get_rate(
                payment_currency_id, company_id, settlement_date, required=True
            )
            target_rate = await CurrencyRate.get_rate(
                target_currency_id, company_id, settlement_date, required=True
            )
            if target_rate:
                settlement_rate = float(target_rate)
                exchange_rate = payment_rate / target_rate

        await document.fetch_related("company", "company__currency")
        company_currency = document.company.currency if document.company else None
        company_rounding = company_currency.rounding if company_currency else 0.01

        Reconciliation = get_model("Reconciliation")
        recv_types = ("Receivable", "Payable")
        target_lines = [
            l for l in (document.entry.lines or []) if l.account and l.account.type in recv_types
        ]
        # Only a payment line on the SAME control account and on the OPPOSITE side can
        # settle the document. Matching across accounts "paid" a credit note with a refund
        # booked to Payable: the document read Paid while Receivable and Payable each kept
        # the full amount open, forever, with nothing left that could clear either.
        document_sides = {(l.account_id, (l.debit - l.credit) > 0) for l in target_lines}
        payment_lines = [
            l
            for l in (self.entry.lines or [])
            if l.account
            and l.account.type in recv_types
            and (l.account_id, (l.debit - l.credit) <= 0) in document_sides
        ]
        if not payment_lines:
            raise UserError(
                t(
                    "Payment {payment} cannot settle {document}: it is booked on a different "
                    "receivable/payable account, or on the same side as the document.",
                    payment=self.number or str(self.id),
                    document=document.number or str(document.id),
                )
            )
        target_ids = {l.id for l in target_lines}

        # Everything from here is in COMPANY currency, because `amount_residual` is. Feeding
        # the document-currency `amount` into the same min() valued a foreign-currency
        # document as though its number were already in the company's own currency.
        #
        # Residuals are tracked here rather than re-read off the records: they are stored
        # calculated fields, so the in-memory copies go stale the moment the first
        # Reconciliation lands and a line used twice would be matched against its opening
        # balance both times.
        residual = {l.id: l.amount_residual for l in target_lines + payment_lines}
        # The settlement's own matches — stamped with the exchange-difference entry below,
        # if one is booked, so undoing the settlement can undo that entry with it.
        settlement_recons = []

        async def _match(line_a, line_b, match_amount, foreign=0.0):
            """Reconcile two lines for `match_amount`, whichever way round they sit;
            `foreign` is what it settles in the document's own currency (0 for an
            exchange-difference leg, which moves no money)."""
            a_balance = line_a.debit - line_a.credit
            d_line, c_line = (line_a, line_b) if a_balance >= 0 else (line_b, line_a)
            # Reconciliation is a cross-domain write the acting user may not have --
            # a trusted side-effect of applying the payment; elevate it.
            with elevate():
                recon = await Reconciliation.create(
                    debit_line=d_line.id,
                    credit_line=c_line.id,
                    amount=match_amount,
                    amount_currency=foreign,
                    currency=target_currency_id,
                    exchange_rate=exchange_rate,
                    date=applied_on,
                )
            for line in (line_a, line_b):
                current = residual.get(line.id, 0)
                residual[line.id] = current - match_amount if current > 0 else current + match_amount
            return recon[0]

        # What this settlement clears off the document: its amount at the document's rate —
        # or, when it closes the document, exactly what the document still carries (the
        # rounding leftover of a settlement in parts is then its exchange difference below).
        clearance = await Reconciliation.clearance(document, amount, document_rate, company_rounding)
        remaining = clearance
        document_cleared = 0.0
        for tgt_line in target_lines:
            if remaining <= 0:
                break
            match_amount = min(remaining, abs(residual.get(tgt_line.id, 0)))
            for pay_line in payment_lines:
                if match_amount <= 0:
                    break
                if pay_line.account_id != tgt_line.account_id:
                    continue
                pay_residual = abs(residual.get(pay_line.id, 0))
                if pay_residual <= 0:
                    continue
                reconcile_amount = min(match_amount, pay_residual)
                settlement_recons.append(await _match(tgt_line, pay_line, reconcile_amount))
                match_amount -= reconcile_amount
                remaining -= reconcile_amount
                document_cleared += reconcile_amount

        # What each match settled in the DOCUMENT's currency: the amount applied, shared over
        # the payment's matches by what each cleared. (The payment's legs carry it at the
        # payment's own rate; the gap to the document's rate is cleared by an exchange leg
        # below, which moves no money — so a share of the document's company amount would
        # understate it: 717.96 applied read as 717.44.)
        matched = sum(float(r.amount) for r in settlement_recons)
        if matched:
            shares = [round_float(amount * float(r.amount) / matched, rounding=rounding) for r in settlement_recons]
            shares[-1] = round_float(amount - sum(shares[:-1]), rounding=rounding)  # they add up to it
            with elevate():
                for recon, share in zip(settlement_recons, shares):
                    await Reconciliation.update([recon], amount_currency=share)

        # A document booked at one rate and settled at another realizes the difference the
        # moment it is settled -- real profit or loss, not presentation. The payment wizard
        # books it inside the settlement entry, which it can because that entry carries both
        # rates on its own legs. Here both entries are already posted and internally
        # balanced, so the gap has nowhere to go: the loop above clears what it can and
        # strands the rest on a control account, leaving the document permanently a few
        # pence short of closed and the gain or loss never recognised. A third, balanced
        # entry is what closes it.
        difference = round_float(
            round_float(amount * settlement_rate, rounding=company_rounding) - clearance,
            rounding=company_rounding,
        )
        if abs(difference) > company_rounding / 2:  # a whole cent is a difference
            is_inbound = document.type in ("Customer Invoice", "Debit Note")
            gain = await Reconciliation.is_exchange_gain(difference, is_inbound)
            # A gain over-values the settlement and so leaves a CREDIT residual behind (the
            # difference's own control leg is the debit that clears it); a loss leaves a
            # DEBIT residual. Which SIDE carries it depends on the direction, so look on
            # both rather than deriving the same fact twice.
            stranded = [
                line
                for line in target_lines + payment_lines
                if (residual.get(line.id, 0) < 0) == gain
                and abs(residual.get(line.id, 0)) > company_rounding / 2
            ]
            if stranded:
                fx_line = await Reconciliation.post_exchange_difference(
                    difference=difference,
                    is_inbound=is_inbound,
                    company_id=company_id,
                    control_account_id=stranded[0].account_id,
                    contact_id=document.contact.id,
                    currency_id=target_currency_id,
                    settlement_date=applied_on,
                    label_reference=document.number,
                )
                residual[fx_line.id] = fx_line.debit - fx_line.credit
                # The difference exists only because of this settlement: record that on
                # the settlement's matches, so unmatching it (cancelling the payment, the
                # document) reverses the difference rather than stranding it on the books.
                if settlement_recons:
                    with elevate():
                        await Reconciliation.update(settlement_recons, exchange_entry=fx_line.entry_id)
                fx_remaining = abs(difference)
                for line in stranded:
                    if fx_remaining <= 0:
                        break
                    # Only lines on the same control account can clear against it.
                    if line.account_id != fx_line.account_id:
                        continue
                    match_amount = min(fx_remaining, abs(residual.get(line.id, 0)))
                    if match_amount <= 0:
                        continue
                    await _match(line, fx_line, match_amount)
                    fx_remaining -= match_amount
                    if line.id in target_ids:
                        document_cleared += match_amount

        # Settled in its own currency, the document may still hold a few fils/cents in the
        # company's (each settlement converts and rounds its own part): a realised exchange
        # difference, booked so the control line closes too.
        if settlement_recons:
            fx_line = await Reconciliation.close_exchange_residue(document, settlement_recons, applied_on)
            if fx_line is not None:
                document_cleared = clearance

        # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
        # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
        # persists both on its own. Recomputing by hand here dates from a time when that chain
        # stopped one model short; it does not any more — which is also why the `applied > 0`
        # test that used to guard the recompute is gone with it.
        #
        # Reported back in the DOCUMENT's currency, measured by what actually came off the
        # document's control lines — including the exchange difference's own contribution,
        # without which a settlement that fully closed the document would report short.
        document_value = clearance
        if document_value <= 0:
            return 0.0
        return round_float(amount * (document_cleared / document_value), rounding=rounding)

    async def report_allocations(self):
        """Build the remittance-advice allocation table for the Payment Receipt report.

        A standalone payment posts a receivable/payable line that later invoices/bills
        clear against via Reconciliation. This traces those reconciliations back to the
        settled FinancialDocuments and returns, per document, the amount applied — plus
        the residual "on account" amount — so the report can render a remittance advice.

        Returned by ReportAction.data_method; merged on top of the serialized record.
        """
        await self.fetch_related("entry", "entry__lines", "entry__lines__account")
        empty = {"allocations": [], "allocated_total": 0.0, "unallocated_amount": self.total_amount}
        if not self.entry:
            return empty

        pay_line_ids = [
            l.id for l in (self.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
        ]
        if not pay_line_ids:
            return empty

        Reconciliation = get_model("Reconciliation")
        recons = (
            await Reconciliation.filter(Q(debit_line__in=pay_line_ids) | Q(credit_line__in=pay_line_ids))
            .prefetch_related("debit_line", "credit_line")
            .all()
        )

        pay_id_set = set(pay_line_ids)
        # Sum the amount applied per settled journal entry (opposite side of each match).
        entry_alloc = {}
        for recon in recons:
            opp = recon.credit_line if recon.debit_line.id in pay_id_set else recon.debit_line
            if not opp:
                continue
            await opp.fetch_related("entry")
            if not opp.entry:
                continue
            entry_alloc[opp.entry.id] = entry_alloc.get(opp.entry.id, 0.0) + recon.amount

        if not entry_alloc:
            return empty

        FinancialDocument = get_model("FinancialDocument")
        docs = await FinancialDocument.filter(entry__in=list(entry_alloc.keys())).prefetch_related("entry").all()

        allocations = []
        allocated_total = 0.0
        for doc in docs:
            applied = entry_alloc.get(doc.entry.id, 0.0) if doc.entry else 0.0
            allocated_total += applied
            allocations.append(
                {
                    "number": doc.number,
                    "type": doc.type,
                    "date": doc.date,
                    "doc_total": doc.total_amount,
                    "allocated": applied,
                }
            )
        allocations.sort(key=lambda a: a["number"] or "")

        total = self.total_amount
        unallocated = total - allocated_total
        return {
            "allocations": allocations,
            "allocated_total": allocated_total,
            "unallocated_amount": unallocated if unallocated > 0 else 0.0,
        }

    async def action_view_entry(self):
        """Open the linked journal entry."""
        await self.fetch_related("entry")
        if not self.entry:
            raise UserError("No journal entry linked to this payment.")
        return await get_action(
            model="JournalEntry",
            record_id=self.entry.id,
        )

    async def action_view_invoices(self):
        """Open list of invoices/bills linked to this payment via JEL reconciliations."""
        await self.fetch_related("entry", "entry__lines", "entry__lines__account")
        if not self.entry:
            raise UserError("No journal entry linked to this payment.")

        Reconciliation = get_model("Reconciliation")
        pay_line_ids = [
            l.id for l in (self.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
        ]

        if not pay_line_ids:
            return await get_action(model="FinancialDocument", global_filter="Q(id__eq=-1)")

        # Find opposite JEL lines and trace to FinancialDocuments. Elevated, as the cancel path
        # is: a billing user reads no reconciliations, and the button was refused outright. Only
        # the trace — the documents it finds are opened below under the user's own access.
        pay_id_set = set(pay_line_ids)
        opposite_entry_ids = set()
        with elevate():
            recons = (
                await Reconciliation.filter(Q(debit_line__in=pay_line_ids) | Q(credit_line__in=pay_line_ids))
                .prefetch_related("debit_line", "credit_line", "debit_line__entry", "credit_line__entry")
                .all()
            )
            for recon in recons:
                opp = recon.credit_line if recon.debit_line_id in pay_id_set else recon.debit_line
                if opp and opp.entry_id:
                    opposite_entry_ids.add(opp.entry_id)

        if not opposite_entry_ids:
            return await get_action(model="FinancialDocument", global_filter="Q(id__eq=-1)")

        FinancialDocument = get_model("FinancialDocument")
        docs = await FinancialDocument.filter(entry__in=list(opposite_entry_ids)).all()
        doc_ids = [d.id for d in docs]

        # `replace_filter`: a payment settles whatever it was reconciled against — a bill,
        # a credit note, a customer invoice. `model=` resolves to the first FinancialDocument
        # action, whose `Q(type='Customer Invoice')` would AND on top and leave a vendor
        # payment's button opening an empty list.
        # One record opens AS that record — a count that reads "1" should not hand
        # back a one-row list to click through. Same rule as the Deliveries,
        # Purchases and Invoices buttons.
        if len(doc_ids) == 1:
            return await get_action(model="FinancialDocument", record_id=doc_ids[0])
        return await get_action(
            model="FinancialDocument",
            global_filter=f"Q(id__in={doc_ids})" if doc_ids else "Q(id__eq=-1)",
            replace_filter=True,
        )

    async def _default_get(cls, context=None):
        # Open with the journal this would have posted to (editable) rather than a
        # required blank — `Journal.resolve_default` already knows the answer.
        defaults = await super()._default_get(context)
        await get_model("Journal").apply_defaults(defaults, {"journal": ['Bank', 'Cash']})
        return defaults
