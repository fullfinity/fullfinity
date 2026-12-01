# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import money_is_zero, round_float
from datetime import date, timedelta
from dateutil.relativedelta import relativedelta


# Document types that resolve to a FinancialDocument (invoice / bill / note).
_FINANCIAL_DOCUMENT_TYPES = ["Customer Invoice", "Vendor Bill", "Credit Note", "Debit Note"]

# Most occurrences one cron run will catch up on for a single schedule.
_MAX_CATCH_UP = 1000


class RecurringEntry(Model):
    """
    Template for recurring accounting entries. Generates a document on a schedule —
    a FinancialDocument (Customer Invoice / Vendor Bill / Credit Note / Debit Note)
    or a balanced Journal Entry.
    """

    _verbose_name = "Recurring Entry"
    _track = True
    _order_by = ["name ASC"]
    # A stopped (or run-out) schedule is the record of what it generated. Active and
    # Paused stay editable on purpose — a price or line change takes effect from the next
    # occurrence. Reset to Draft is the way back, and moves only `state`.
    _controlled_edits = [{
        "rows": True,
        "id": "recurring_done",
        "condition": "Q(state='Done')",
        "exclusions": ["state"],
        "message": "This schedule has ended. Reset it to draft to change it and start it again.",
    }]

    name = Char(
        max_length=255,
        description="Name",
        required=True,
    )
    contact = ManyToOne(
        "Contact",
        related_name="recurring_entries",
        description="Contact",
        hint="The customer or vendor. Not used for Journal Entries.",
        on_delete="CASCADE",
    )
    company = ManyToOne(
        "Company",
        related_name="recurring_entries",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    journal = ManyToOne(
        "Journal",
        related_name="recurring_entries",
        description="Journal",
        on_delete="SET NULL",
        filter="(Q(company__eq=company) | Q(company__isnull=True)) & Q(type__in=['Sale', 'Purchase', 'Miscellaneous'])",
        # The company's journal for the document type, however the schedule is made — and
        # still the user's to change.
        calculate="compute_journal",
        store=True,
        readonly=False,
    )
    currency = ManyToOne(
        "Currency",
        related_name="recurring_entries",
        description="Currency",
        default=lambda self: self.get_default_currency(),
        on_delete="SET NULL",
    )
    # The contact's terms for this side (else the company default) and tax rule, derived
    # and still editable, and carried onto every document the schedule raises — whose
    # lines charge the schedule's taxes through that rule.
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="recurring_entries",
        description="Payment Terms",
        on_delete="SET NULL",
        calculate="compute_payment_terms",
        store=True,
        readonly=False,
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="recurring_entries",
        description="Tax Rule",
        on_delete="SET NULL",
        calculate="compute_tax_rule",
        store=True,
        readonly=False,
    )
    type = Selection(
        choices=["Customer Invoice", "Vendor Bill", "Credit Note", "Debit Note", "Journal Entry"],
        default="Customer Invoice",
        description="Document Type",
        required=True,
    )
    reference = Char(
        max_length=255,
        description="Reference",
        hint="Copied onto each generated document. Defaults to the schedule name.",
    )
    narration = Text(
        description="Narration",
        hint="Narration copied onto generated Journal Entries.",
    )
    lines = OneToMany(
        "RecurringEntryLine",
        related_name="recurring_entry",
        description="Line Items",
        clone=True,
    )

    # Scheduling
    frequency = Integer(
        description="Every",
        required=True,
        default=1,
    )
    frequency_unit = Selection(
        choices=["Days", "Weeks", "Months", "Years"],
        default="Months",
        description="Period",
        required=True,
    )
    start_date = Date(
        description="Start Date",
        required=True,
        default=lambda self: company_today(),
    )
    end_date = Date(
        description="End Date",
        hint="Leave blank for no end date",
    )
    next_date = Date(
        description="Next Date",
        required=True,
        default=lambda self: company_today(),
    )

    # Status
    state = Selection(
        choices=["Draft", "Active", "Paused", "Done"],
        default="Draft",
        description="Status",
    )
    entries_count = Integer(
        description="Entries Generated",
        default=0,
        readonly=True,
    )
    last_date = Date(
        description="Last Generated",
        readonly=True,
    )

    # Auto-posting option
    auto_post = Boolean(
        default=False,
        description="Auto-post Entries",
        hint="Automatically post each generated document",
    )

    @Model.validate("type", "auto_post", "company")
    async def validate_posted_credit_notes_can_cite(self):
        """Refuse, where it is set up, a schedule that would post credit notes in a country
        that requires each to cite the invoice it corrects: a recurring credit note names no
        invoice, so every one would be refused — failing at each run instead of once, here.
        Left unposted, each can be given its invoice before it is posted."""
        if self.type != "Credit Note" or not self.auto_post or not self.company_id:
            return
        company = await get_model("Company").filter(id=self.company_id).first()
        if company is None or not company.country_id:
            return
        regime = (await get_model("InvoiceRegime").for_countries([company.country_id])).get(company.country_id)
        if regime and (regime.credit_note_cites_invoice or regime.credit_note_states_correction):
            raise ValidationError(t(
                "In {country}, a credit note must name the invoice it corrects, and a recurring "
                "one names none. Turn off Auto-post Entries so each credit note can be given its "
                "invoice before it is posted.",
                country=(await get_model("Country").filter(id=company.country_id).first()).name,
            ))

    # Per-period totals (invoice-family types; zero for Journal Entry, whose totals
    # show as debit/credit column sums on the lines list).
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total_tax = Monetary(
        description="Taxes",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total_amount = Monetary(
        description="Total",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    # Journal-entry totals (zero for invoice-family types).
    total_debit = Monetary(
        description="Total Debit",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total_credit = Monetary(
        description="Total Credit",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )

    async def get_default_currency(self):
        """Default to the company's currency so Monetary fields render a symbol."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate(
        "type",
        "lines",
        "lines__quantity",
        "lines__unit_price",
        "lines__taxes",
        "lines__debit",
        "lines__credit",
        "company",
        "currency",
    )
    async def compute_totals(self):
        """Per-period totals, branched by document type.

        Journal Entry → total debit / total credit (the invoice fields stay zero).
        Invoice family → subtotal / tax / total (the journal fields stay zero).
        """
        Tax = get_model("Tax")
        for record in self:
            lines = record.lines or []
            record.subtotal = 0.0
            record.total_tax = 0.0
            record.total_amount = 0.0
            record.total_debit = 0.0
            record.total_credit = 0.0
            if record.type == "Journal Entry":
                record.total_debit = sum(line.debit for line in lines)
                record.total_credit = sum(line.credit for line in lines)
                # When balanced, debit == credit; surface it as the entry's Total.
                record.total_amount = record.total_debit
                continue
            subtotal = 0.0
            total_tax = 0.0
            for line in lines:
                # The figures the generated invoice's line will carry (Tax.compute_line).
                amounts = await Tax.compute_line(
                    line.taxes, line.quantity, line.unit_price, currency=record.currency
                )
                subtotal += amounts["subtotal"]
                total_tax += amounts["tax"]
            rounding = (record.currency.rounding if record.currency else None) or 0.01
            record.subtotal = round_float(subtotal, rounding=rounding)
            record.total_tax = round_float(total_tax, rounding=rounding)
            record.total_amount = round_float(subtotal + total_tax, rounding=rounding)

    async def action_start(self):
        """Activate the schedule after validating its lines for the document type."""
        if self.state != "Draft":
            raise UserError("Only draft recurring entries can be started.")
        await self._validate_lines()
        self.state = "Active"
        await self.save()

    async def action_pause(self):
        """Pause the schedule."""
        if self.state != "Active":
            raise UserError("Only active recurring entries can be paused.")
        self.state = "Paused"
        await self.save()

    async def action_resume(self):
        """Resume a paused schedule."""
        if self.state != "Paused":
            raise UserError("Only paused recurring entries can be resumed.")
        self.state = "Active"
        await self.save()

    async def action_stop(self):
        """Stop the schedule permanently."""
        if self.state not in ["Active", "Paused"]:
            raise UserError("Only active or paused recurring entries can be stopped.")
        self.state = "Done"
        await self.save()

    async def action_reset(self):
        """Reset to draft state."""
        if self.state != "Done":
            raise UserError("Only done recurring entries can be reset to draft.")
        self.state = "Draft"
        await self.save()

    async def _validate_lines(self):
        """Ensure the template's lines make sense for its document type."""
        await self.fetch_related("lines", "currency")
        lines = self.lines or []
        if self.type == "Journal Entry":
            if len(lines) < 2:
                raise UserError("A recurring journal entry needs at least two lines.")
            total_debit = sum(line.debit for line in lines)
            total_credit = sum(line.credit for line in lines)
            if not money_is_zero(total_debit - total_credit, self.currency):
                raise UserError(
                    t(
                        "A recurring journal entry must be balanced. Debit: {debit}, Credit: {credit}.",
                        debit=format_monetary(total_debit, self.currency, locale=await ambient_number_locale()),
                        credit=format_monetary(total_credit, self.currency, locale=await ambient_number_locale()),
                    )
                )
        else:
            if not lines:
                raise UserError("At least one line item is required.")
            if not self.contact:
                raise UserError("A customer or vendor is required for this document type.")

    def _journal_type(self) -> str:
        if self.type in ("Vendor Bill", "Debit Note"):
            return "Purchase"
        if self.type == "Journal Entry":
            return "Miscellaneous"
        return "Sale"

    async def get_journal_by_type(self):
        """The journal for this template's document type and company: Sale for customer
        invoices / credit notes, Purchase for vendor bills / debit notes, Miscellaneous for
        journal entries.

        Journal.resolve_default — the company's own, else a shared one, never another
        company's. This used to fall back to the first journal of the type ANYWHERE, so a
        company without one generated its documents into a different legal entity's books.
        """
        company_id = self.company_id
        if not company_id:
            company = await get_user_company(self)
            company_id = company.id if company else None
        return await get_model("Journal").resolve_default(company_id, self._journal_type())

    @Model.calculate("type", "company")
    async def compute_journal(self):
        found = {}
        for record in self:
            key = (record.company_id, record._journal_type())
            if key not in found:
                found[key] = await record.get_journal_by_type()
            record.journal = found[key]

    def _tax_side(self) -> str:
        return "Purchase" if self.type in ("Vendor Bill", "Debit Note") else "Sale"

    @Model.calculate("contact", "type", "company")
    async def compute_payment_terms(self):
        """The contact's terms for this side, else the company default
        (PaymentTerm.for_contact). A journal entry has no terms."""
        PaymentTerm = get_model("PaymentTerm")
        for record in self:
            record.payment_terms = (
                None
                if record.type == "Journal Entry"
                else await PaymentTerm.for_contact(record.contact, record._tax_side(), record.company_id)
            )

    @Model.calculate("contact", "type", "company")
    async def compute_tax_rule(self):
        TaxRule = get_model("TaxRule")
        for record in self:
            record.tax_rule = (
                await TaxRule.get_tax_rule(record.contact, record.company)
                if record.contact and record.type != "Journal Entry"
                else None
            )

    def _occurrence(self, anchor: date, k: int) -> date:
        """The k-th occurrence after `anchor` — always counted FROM the anchor, never from
        the previous occurrence. Stepping a month at a time from the last date drifts: a
        schedule starting 31 January lands on 28 February and stays on the 28th for ever
        after, because each step only knows the date before it. Counted from the anchor,
        February is the 28th and March is the 31st again."""
        step = self.frequency or 1
        if self.frequency_unit == "Days":
            return anchor + timedelta(days=step * k)
        if self.frequency_unit == "Weeks":
            return anchor + timedelta(weeks=step * k)
        if self.frequency_unit == "Years":
            return anchor + relativedelta(years=step * k)
        return anchor + relativedelta(months=step * k)

    def _calculate_next_date(self, from_date: date) -> date:
        """The first occurrence of the schedule strictly after `from_date`, on the grid the
        start date anchors (see `_occurrence`)."""
        anchor = self.start_date or from_date
        if from_date < anchor:
            return anchor
        step = self.frequency or 1
        if self.frequency_unit in ("Days", "Weeks"):
            days = step * (7 if self.frequency_unit == "Weeks" else 1)
            k = (from_date - anchor).days // days + 1
        else:
            months = step * (12 if self.frequency_unit == "Years" else 1)
            elapsed = (from_date.year - anchor.year) * 12 + from_date.month - anchor.month
            # One period short of the answer — the loop below walks forward to it.
            k = max(1, elapsed // months - 1)
        while self._occurrence(anchor, k) <= from_date:
            k += 1
        return self._occurrence(anchor, k)

    async def _resolve_journal(self):
        """Return this template's journal, falling back to a type/company default."""
        journal = self.journal
        if not journal:
            journal = await self.get_journal_by_type()
        if not journal:
            raise UserError(t("No journal found for document type '{type}'.", type=self.type))
        return journal

    def _advance_schedule(self, generated_on: date):
        """Bump counters and the next date after a successful generation."""
        self.entries_count = (self.entries_count) + 1
        self.last_date = generated_on
        self.next_date = self._calculate_next_date(generated_on)
        if self.end_date and self.next_date > self.end_date:
            self.state = "Done"

    async def generate(self):
        """Generate one document from this template, dispatching on document type."""
        await self._validate_lines()
        if self.type == "Journal Entry":
            return await self._generate_journal_entry()
        return await self._generate_financial_document()

    async def _generate_financial_document(self):
        """Generate a FinancialDocument (invoice / bill / credit or debit note)."""
        await self.fetch_related(
            "contact",
            "company",
            "journal",
            "currency",
            "payment_terms",
            "lines",
            "lines__product",
            "lines__account",
            "lines__uom",
            "lines__taxes",
        )

        journal = await self._resolve_journal()

        # The due date follows the payment terms on the document itself
        # (FinancialDocument.compute_due_date).
        document_date = self.next_date

        document = await get_model("FinancialDocument").create(
            type=self.type,
            contact=self.contact.id,
            company=self.company.id,
            journal=journal.id,
            currency=self.currency.id if self.currency else None,
            payment_terms=self.payment_terms.id if self.payment_terms else None,
            tax_rule=self.tax_rule_id,
            date=document_date,
            reference=self.reference or f"Recurring: {self.name}",
            recurring_entry=self.id,
            # A recurring credit note says why it is issued, where the country requires it
            # (InvoiceRegime). It names no invoice: where one must be cited, posting it says so.
            credit_reason=(self.reference or self.name) if self.type == "Credit Note" else None,
        )

        # Copy lines. The schedule's taxes are the ones its author chose, charged through
        # this contact's rule (TaxRule.applied_taxes) and given at create — linking them
        # afterwards stacked them on top of the product's own. A schedule line names a
        # product TEMPLATE and a document line a VARIANT: passing the template's id put
        # whichever variant shared that number on the document. The template's sole
        # variant is the honest answer; a product with several has none to pick.
        TaxRule = get_model("TaxRule")
        line_commands = []
        for line in self.lines:
            variant = await line.product.sole_variant() if line.product else None
            taxes = await TaxRule.applied_taxes(
                line.taxes, self.tax_rule_id, product=line.product,
            )
            line_commands.append(
                [
                    "create",
                    {
                        "product": variant.id if variant else None,
                        "description": line.description,
                        "quantity": line.quantity,
                        "uom": line.uom.id if line.uom else None,
                        "unit_price": line.unit_price,
                        "account": line.account.id,
                        "taxes": [["set", [tax.id for tax in taxes]]],
                    },
                ]
            )
        await document.update(lines=line_commands)

        if self.auto_post:
            await document.post()

        self._advance_schedule(document_date)
        await self.save()
        return document

    async def _generate_journal_entry(self):
        """Generate a balanced Journal Entry from debit/credit template lines."""
        await self.fetch_related(
            "company",
            "company__currency",
            "journal",
            "currency",
            "lines",
            "lines__account",
            "lines__contact",
        )

        journal = await self._resolve_journal()
        entry_date = self.next_date
        company_currency = self.company.currency if self.company else None
        # The template's debit/credit are stated in the ENTRY's currency. A journal line's
        # debit/credit are the company's books, so each occurrence converts at the rate of
        # its OWN date (a monetary item is recorded at the spot rate on the transaction
        # date) — never a rate stored once on the template, and never at par. The figure
        # in the entry's currency travels as `amount_currency`.
        line_currency = self.currency or company_currency
        rate = 1.0
        if line_currency and company_currency and line_currency.id != company_currency.id:
            rate = await get_model("CurrencyRate").get_rate(
                line_currency.id, self.company.id, entry_date, required=True
            )
        rounding = (company_currency.rounding if company_currency else None) or 0.01
        booked = [
            (
                line,
                round_float(line.debit * rate, rounding=rounding),
                round_float(line.credit * rate, rounding=rounding),
            )
            for line in self.lines
        ]
        # Converting each line separately can leave the entry a cent out of balance even
        # though the template balances; the drift goes on the largest line, so the entry
        # balances to the company currency's rounding without moving any line visibly.
        drift = round_float(
            sum(debit for _, debit, _ in booked) - sum(credit for _, _, credit in booked),
            rounding=rounding,
        )
        if drift and booked:
            index = max(range(len(booked)), key=lambda i: max(booked[i][1], booked[i][2]))
            line, debit, credit = booked[index]
            if debit:
                debit = round_float(debit - drift, rounding=rounding)
            else:
                credit = round_float(credit + drift, rounding=rounding)
            booked[index] = (line, debit, credit)

        entry = await get_model("JournalEntry").create(
            journal=journal.id,
            date=entry_date,
            reference=self.reference or f"Recurring: {self.name}",
            narration=self.narration,
            currency=(line_currency.id if line_currency else None),
            recurring_entry=self.id,
        )

        line_commands = []
        for line, debit, credit in booked:
            label = line.description or (line.account.display_name if line.account else self.name)
            line_commands.append(
                [
                    "create",
                    {
                        "account": line.account.id,
                        "label": label,
                        "debit": debit,
                        "credit": credit,
                        "contact": line.contact.id if line.contact else None,
                        "currency": line_currency.id if line_currency else None,
                        "amount_currency": line.debit - line.credit,
                    },
                ]
            )
        await entry.update(lines=line_commands)

        if self.auto_post:
            await entry.post()

        self._advance_schedule(entry_date)
        await self.save()
        return entry

    async def action_view_generated(self):
        """Open the documents this schedule has generated."""
        if self.type == "Journal Entry":
            return await get_action(
                identifier="journal_entry_action",
                global_filter=f"Q(recurring_entry__eq={self.id})",
            )
        action_by_type = {
            "Customer Invoice": "financial_document_customer_invoice_action",
            "Vendor Bill": "financial_document_vendor_bill_action",
            "Credit Note": "financial_document_credit_note_action",
            "Debit Note": "financial_document_debit_note_action",
        }
        return await get_action(
            identifier=action_by_type[self.type],
            global_filter=f"Q(recurring_entry__eq={self.id})",
        )

    async def action_generate_now(self):
        """Manually generate the next document and open it."""
        if self.state not in ["Active", "Paused"]:
            raise UserError("Can only generate from active or paused recurring entries.")

        document = await self.generate()

        model = "JournalEntry" if self.type == "Journal Entry" else "FinancialDocument"
        return await get_action(
            model=model,
            record_id=document.id,
        )

    async def cron_generate_entries(cls):
        """
        Cron entry point: generate every occurrence that has come due on every active
        schedule — all of them, not one per run: a job that ran late (or a server that was
        down) owes each missed period, and the last one before the end date is owed even
        when the end date itself has passed.

        Each occurrence is generated under its own savepoint. A failure (posting refused,
        a rate missing) leaves nothing behind — no orphan draft, no counter moved — so the
        next run retries the same date instead of raising a duplicate draft beside the
        first; and it stops that schedule only, never the others.
        """
        # Each schedule is due on its own company's day. Fetch everything due by the latest
        # "today" anywhere (UTC + 1 day covers every zone), then hold each to its company's.
        horizon = (utc_now() + timedelta(days=1)).date()
        due = await cls.filter(Q(state="Active") & Q(next_date__lte=horizon)).all()

        for rec_id in [rec.id for rec in due]:
            # Generous bound on one run's catch-up — a daily schedule years behind.
            for _ in range(_MAX_CATCH_UP):
                rec = await cls.filter(id=rec_id).first()
                if rec is None or rec.state != "Active":
                    break
                today = await company_today(rec.company_id)
                last_due = min(today, rec.end_date) if rec.end_date else today
                if rec.next_date > last_due:
                    if rec.end_date and rec.next_date > rec.end_date:
                        await rec.update(state="Done")
                    break
                due_date = rec.next_date
                try:
                    async with savepoint():
                        await rec.generate()
                except Exception as exc:
                    logger.exception(
                        "Recurring entry %s could not generate its %s occurrence", rec_id, due_date
                    )
                    # Retried every run; a fault that repeats stops this schedule's entries
                    # (rent, accruals) while it still reads Active — so it is written on it.
                    rec = await cls.filter(id=rec_id).first()
                    await rec._note_failure_once(t(
                        "The occurrence due {date} could not be generated, so this schedule is "
                        "behind: {error}", date=readable_date(due_date),
                        error=(str(exc) or t("an unexpected error"))[:300]))
                    break


    async def _note_failure_once(self, text):
        """Write a scheduled job's failure on this record — once per distinct error, so a fault
        that repeats every run reads as one standing note, not a new one every day. Its own
        savepoint: it must land although the work it describes was rolled back."""
        Message = get_model("Message")
        try:
            async with savepoint():
                last = await Message.filter(
                    model="RecurringEntry", document=self.id, message_type="Note"
                ).order_by("id DESC").first()
                if last and last.content == text:
                    return
                await Message.create(content=text, model="RecurringEntry", document=self.id, message_type="Note")
        except Exception:
            logger.exception("Could not record a failure on %s %s", "RecurringEntry", self.id)

class RecurringEntryLine(Model):
    """
    Line template for a recurring entry. Carries invoice-style fields
    (product/quantity/unit_price/taxes) and journal-style fields (debit/credit);
    which apply depends on the parent entry's type.
    """

    _verbose_name = "Recurring Entry Line"
    _name_field = "description"

    recurring_entry = ManyToOne(
        "RecurringEntry",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
    )
    entry_type = Selection(
        choices=["Customer Invoice", "Vendor Bill", "Credit Note", "Debit Note", "Journal Entry"],
        description="Entry Type",
        related_field="recurring_entry__type",
    )
    product = ManyToOne(
        "Product",
        related_name="recurring_entry_lines",
        description="Product",
        on_delete="SET NULL",
    )
    # What picking a product decides — text, unit, price, account, taxes — derived on
    # every way a schedule is made (editable computes, see `compute_from_product`), kept
    # once somebody gives it, derived again when the product changes.
    description = Text(
        description="Description",
        calculate="compute_description",
        store=True,
        readonly=False,
    )
    account = ManyToOne(
        "Account",
        related_name="recurring_entry_lines",
        required=True,
        description="Account",
        on_delete="RESTRICT",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    contact = ManyToOne(
        "Contact",
        related_name="recurring_entry_lines",
        description="Contact",
        hint="Optional contact for journal-entry lines (e.g. receivable/payable).",
        on_delete="SET NULL",
    )
    quantity = Float(
        description="Quantity",
        default=1.0,
        precision="uom__rounding",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="recurring_entry_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="recurring_entry_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    unit_price = Monetary(
        description="Unit Price",
        currency_field="currency",
        calculate="compute_unit_price",
        store=True,
        readonly=False,
    )
    # Journal-entry amounts, in the ENTRY's currency — each generated entry converts them
    # into the company's books at its own date's rate.
    debit = Monetary(
        description="Debit",
        default=0.0,
        currency_field="currency",
    )
    credit = Monetary(
        description="Credit",
        default=0.0,
        currency_field="currency",
    )
    taxes = ManyToMany(
        "Tax",
        through="FkRecurringEntryLineTax",
        related_name="recurring_entry_lines",
        description="Taxes",
        filter="Q(applies_on='Sale') | Q(applies_on='Both')",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_subtotal",
        store=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="recurring_entry_lines",
        description="Currency",
        store=False,
        related_field="recurring_entry__currency",
        on_delete="SET NULL",
    )

    @Model.calculate("quantity", "unit_price", "taxes", "currency")
    async def compute_subtotal(self):
        """The line's NET — the same figure the schedule's header sums, and the net of
        the invoice line it generates (Tax.compute_line)."""
        Tax = get_model("Tax")
        for record in self:
            amounts = await Tax.compute_line(
                record.taxes, record.quantity, record.unit_price, currency=record.currency
            )
            record.subtotal = amounts["subtotal"]

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # The same answers an invoice line gives (Account.product_line_accounts,
    # FinancialDocumentLine.product_unit_price), so the documents a schedule raises book
    # and price a product exactly as one raised by hand. A journal-entry template's lines
    # carry debits and credits on accounts somebody chose: the product names nothing there.

    @Model.calculate("product", "recurring_entry")
    async def compute_from_product(self):
        """The unit, account and taxes the product gives the line."""
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product",
            "product__uom",
            "product__sale_taxes",
            "product__purchase_taxes",
            "recurring_entry",
        )
        accounts = await get_model("Account").product_line_accounts([
            (line.product, line.recurring_entry._tax_side(), line.recurring_entry.company_id)
            if line.product and line.recurring_entry and line.recurring_entry.type != "Journal Entry"
            else None
            for line in lines
        ])
        TaxRule = get_model("TaxRule")
        for line, account in zip(lines, accounts):
            entry = line.recurring_entry
            if not line.product:
                line.uom = None
                line.account = line.account   # required, and the author's on a free-text line
                line.taxes = []
                continue
            line.uom = line.product.uom
            if entry and entry.type == "Journal Entry":
                line.account = line.account
                line.taxes = []
                continue
            line.account = account or line.account
            # The product's own taxes for this side. A schedule is a TEMPLATE: its lines
            # hold the taxes its author chose, and the contact's rule is applied to them on
            # each document it raises (TaxRule.applied_taxes in
            # _generate_financial_document) — so no rule here.
            side = entry._tax_side() if entry else "Sale"
            line.taxes = await TaxRule.applied_taxes(
                line.product.purchase_taxes if side == "Purchase" else line.product.sale_taxes,
                None,
                product=line.product,
            )

    @Model.calculate("product")
    async def compute_description(self):
        await self.fetch_related("product")
        for line in self:
            # A line with no product says what was typed.
            line.description = line.product.display_name if line.product else line.description

    @Model.calculate("product", "recurring_entry")
    async def compute_unit_price(self):
        """The product's price in the schedule's currency, per the product's own unit."""
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product",
            "product__uom",
            "product__currency",
            "recurring_entry",
            "recurring_entry__currency",
            "recurring_entry__company",
            "recurring_entry__company__currency",
        )
        DocumentLine = get_model("FinancialDocumentLine")
        for line in lines:
            entry = line.recurring_entry
            if not line.product or (entry and entry.type == "Journal Entry"):
                line.unit_price = line.unit_price if line.unit_price is not None else 0.0
                continue
            line.unit_price = await DocumentLine.product_unit_price(
                line.product,
                entry._tax_side() if entry else "Sale",
                currency=entry.currency if entry else None,
                company=entry.company if entry else None,
            )

    @Model.ui_effect("product")
    async def update_from_product(self):
        """Clearing the product clears its derivation — a template that keeps the old
        product's description, price and account generates every future entry from a
        product the line no longer names. (Picking one derives the line through its
        computes, on every path.)"""
        if self.product:
            return
        self.description = ""
        self.uom = None
        self.unit_price = 0.0
        self.account = None
        self.taxes = []


class FkRecurringEntryLineTax(Model):
    """Junction table for recurring entry line taxes."""

    recurring_entry_line = ManyToOne(
        "RecurringEntryLine",
        related_name="recurring_line_taxes",
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="tax_recurring_lines",
        on_delete="CASCADE",
    )
