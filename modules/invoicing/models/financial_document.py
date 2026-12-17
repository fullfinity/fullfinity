# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import currency_display_dict
from fullfinity.engine.utils import round_float, is_zero, money_is_zero
from datetime import date as _date, date, timedelta
from collections import defaultdict

from ._exchange_rate import apply_create_rate, apply_write_rate

# What reversing a document of each type creates (`action_create_reversal`), and so what a
# posted reversal settles against (`_settle_against_reversed`).
_REVERSAL_TYPE = {"Customer Invoice": "Credit Note", "Vendor Bill": "Debit Note"}

# Every document type opens through its own menu action, so a row pointing at one has to
# name the matching action rather than the model.
_DOCUMENT_ACTIONS = {
    "Customer Invoice": "financial_document_customer_invoice_action",
    "Vendor Bill": "financial_document_vendor_bill_action",
    "Credit Note": "financial_document_credit_note_action",
    "Debit Note": "financial_document_debit_note_action",
}


def _document_action(record_type):
    return _DOCUMENT_ACTIONS.get(record_type, "financial_document_customer_invoice_action")


class FinancialDocument(Model):
    _verbose_name = "Financial Document"
    _global_search = True
    _name_field = "number"
    # An invoice number is unique WITHIN its company — each company numbers from its own
    # journal sequence, so two companies may both hold INV-2026-00001. Drafts carry NULL
    # and never collide.
    _unique_together = [("company", "number")]
    # Numbered from the JOURNAL's series — a company runs several and each numbers
    # separately — but SCOPED to the company, which is the boundary this constraint is
    # keyed on. The series is carried by the prefix (and is what the numbering lock keys
    # on), so journals stay independent without the scope having to be finer than the
    # constraint; two journals sharing one sequence then correctly share one run.
    # `assign` and not `create`: the number is earned at posting, so a draft that is
    # abandoned never spends one. Gapless numbering is a legal requirement in a good many
    # jurisdictions, and a number spent on a document that never existed is a gap.
    _numbering = {
        "number": {
            "when": "assign",
            "sequence_path": "journal__numbering_sequence",
            "date": "date",
        },
    }
    _order_by = ["date DESC", "id DESC"]  # newest documents first; id breaks same-date ties
    _collaborate = True
    _track = True
    _follow_fields = ["user", "contact"]  # the salesperson and the customer/vendor follow the document

    # Restrict field editing when document is Posted or Cancelled
    # Only these fields can be modified in those states
    # Note: Computed fields are automatically allowed via elevate() in compute methods
    _controlled_edits = [{
        "rows": False,
        "exclusions": ["terms_conditions", "state"],
        "condition": "Q(state__in=['Posted', 'Cancelled'])",
    }]

    number = Char(
        max_length=50,
        description="Number",
        clone=False,
        # EMPTY until the document is posted — never the word "Draft".
        #
        # A placeholder is a non-number pretending to be one: every draft in a company
        # holds the same value, so a unique constraint could never be applied — which is
        # why invoice numbers had no uniqueness at all, on the documents where the law is
        # strictest. Postgres treats each NULL as distinct, so any number of drafts
        # coexist while two posted documents cannot share a number.
        #
        # `post()` assigns it, from the journal's own sequence — and journals belong to a
        # company, which is what makes the numbering per company. Assigning it there and
        # not at create is deliberate: an abandoned draft must not spend a number, because
        # gapless numbering is a legal requirement in a good many jurisdictions.
    )
    date = Date(description="Date", required=True, default=lambda self: company_today())
    due_date = Date(
        description="Due Date",
        required=True,
        # When the payment terms say, from the document date — on every way a document is
        # raised (PaymentTerm.final_due_date), and still the user's to change. It used to
        # follow the terms through the form's effect alone, so an invoice raised anywhere
        # else on Net 30 was due the day it was issued.
        calculate="compute_due_date",
        store=True,
        readonly=False,
    )
    # WHEN the goods were delivered or the service performed — which the law of many
    # countries (Germany, France, the UK, the Gulf) requires an invoice to state, and which
    # is often not the day it is issued. A single date, or the START of a period when
    # `supply_end_date` is set (a month of service, a subscription's billing period).
    # Blank means "the invoice date", and the printed invoice says so where the regime
    # requires the statement — it never invents a different date.
    supply_date = Date(
        description="Supply Date",
        hint="When the goods were delivered or the service started. Leave blank when it is the invoice date.",
    )
    supply_end_date = Date(
        description="Supply Period End",
        hint="For a service supplied over a period: its last day. Leave blank for a single date.",
    )

    state = Selection(
        choices=["Draft", "Posted", "Cancelled"],
        description="State",
        default="Draft",
        max_length=50,
        clone=False,
    )
    payment_status = Selection(
        choices=["Unpaid", "Partially Paid", "Paid"],
        description="Payment Status",
        default="Unpaid",
        max_length=20,
        calculate="compute_payment_status",
        track=True,
        store=True,
        clone=False,
    )
    # The settlement as the document's READER says it. An invoice's open amount is owed by
    # the customer; a credit note's is credit they hold. `payment_status` names both
    # "Unpaid", which on a credit note read as a bill to pay — so what a customer sees
    # (the portal) shows this instead. Derived from `payment_status` and nothing else.
    balance_status = Selection(
        choices=["Unpaid", "Partially Paid", "Paid", "Credit Available", "Partially Settled", "Settled"],
        description="Balance",
        calculate="compute_balance_status",
        store=False,
        hint="Whether an invoice is paid, or what is left of a credit note's credit.",
    )
    contact = ManyToOne(
        "Contact",
        related_name="financial_documents",
        required=True,
        description="Contact",
        on_delete="RESTRICT",
        searchable=True,
    )
    invoice_address = ManyToOne(
        "Contact",
        related_name="financial_documents_invoice",
        description="Invoice Address",
        on_delete="SET NULL",
    )
    delivery_address = ManyToOne(
        "Contact",
        related_name="financial_documents_delivery",
        description="Delivery Address",
        on_delete="SET NULL",
    )
    place_of_supply = ManyToOne(
        "CountryState",
        related_name="financial_documents",
        description="Place of Supply",
        hint="The state this supply is made in: a registered customer's own state, else the "
        "delivery address's. It decides between taxes charged within a state and between "
        "states (India: CGST + SGST or IGST).",
        on_delete="SET NULL",
        calculate="compute_place_of_supply",
        store=True,
        readonly=False,
    )
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="financial_documents",
        description="Payment Terms",
        on_delete="SET NULL",
        # The contact's terms (customer or vendor, by document type) and tax rule, on every
        # way a document is raised — and still editable. A document raised from an order
        # passes the order's own, which stand.
        calculate="compute_payment_terms",
        store=True,
        readonly=False,
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="financial_documents",
        description="Tax Rule",
        hint="Apply specific tax rules based on customer location",
        on_delete="SET NULL",
        calculate="compute_tax_rule",
        store=True,
        readonly=False,
    )
    company = ManyToOne(
        "Company",
        related_name="financial_documents",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    user = ManyToOne(
        "User",
        related_name="financial_documents",
        description="Salesperson",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )

    journal = ManyToOne(
        "Journal",
        related_name="financial_documents",
        required=True,
        description="Journal",
        on_delete="RESTRICT",
        filter="(Q(company__eq=company) | Q(company__isnull=True)) & Q(type__in=['Sale', 'Purchase'])",
        # The company's journal for this side (Journal.resolve_default), on every way a
        # document is raised — and still the user's to change.
        calculate="compute_journal",
        store=True,
        readonly=False,
    )
    type = Selection(
        choices=["Customer Invoice", "Vendor Bill", "Credit Note", "Debit Note"],
        description="Type",
        required=True,
    )
    # WHICH SIDE of the business the document is on — sold to a customer, or bought from a
    # vendor. A line's product picker (and the product catalog) offers only what that side
    # may trade in: see FinancialDocumentLine.product. Derived from `type`, never stored.
    is_sale_document = Boolean(
        calculate="compute_document_side",
        store=False,
        description="Sale Document",
    )
    is_purchase_document = Boolean(
        calculate="compute_document_side",
        store=False,
        description="Purchase Document",
    )
    currency = ManyToOne(
        "Currency",
        related_name="financial_documents",
        description="Currency",
        on_delete="RESTRICT",
        # The company's own, unless the document is raised in another (an order in a
        # foreign currency passes its own, which stands).
        calculate="compute_currency",
        store=True,
        readonly=False,
    )
    exchange_rate = Float(
        description="Exchange Rate",
        default=1.0,
        precision=10,
        hint="Rate at document date: 1 unit of document currency = X units of company currency",
    )
    company_currency = ManyToOne(
        "Currency",
        related_name="financial_documents_company_currency",
        description="Company Currency",
        on_delete="SET NULL",
        related_field="company__currency",
        store=False,
    )
    amount_company_currency = Monetary(
        description="Amount (Company Currency)",
        calculate="compute_company_currency_amount",
        store=True,
        currency_field="company_currency",
        hint="Total amount converted to company currency at document exchange rate",
    )
    lines = OneToMany(
        "FinancialDocumentLine",
        related_name="financial_document",
        description="Invoice Lines",
        # Composition: lines have no life outside their document, and the reversal flow
        # (create_reversal) clones the document to build the credit/debit note — without
        # this the reversal would come out with no lines and a zero total.
        clone=True,
    )
    subtotal = Monetary(description="Subtotal", calculate="compute_totals", store=True, currency_field="currency")

    total_amount = Monetary(
        description="Total Amount", calculate="compute_totals", store=True, currency_field="currency"
    )
    total_tax = Monetary(description="Total Tax", calculate="compute_totals", store=True, currency_field="currency")
    total_due = Monetary(description="Total Due", calculate="compute_totals", store=True, currency_field="currency")
    amount_paid = Monetary(description="Amount Paid", calculate="compute_totals", store=True, currency_field="currency")
    # What the document's goods cost and what it earned on them — customer invoices and
    # credit notes only (a bill has no margin). Revenue is the untaxed subtotal, so an
    # invoice-wide discount line lowers the margin as it lowers the invoice. Seen only by
    # the Costs & Margins group, like the line figures they total.
    total_cost = Monetary(
        description="Total Cost",
        calculate="compute_margin",
        store=True,
        currency_field="currency",
        groups=["invoicing_costs_margins"],
        hint="Sum of line costs (unit cost × quantity).",
    )
    margin = Monetary(
        description="Margin",
        calculate="compute_margin",
        store=True,
        currency_field="currency",
        groups=["invoicing_costs_margins"],
        hint="Untaxed total after all discounts, minus total cost.",
    )
    margin_percent = Float(
        description="Margin %",
        default=0.0,
        calculate="compute_margin",
        store=True,
        groups=["invoicing_costs_margins"],
        hint="Margin as a percentage of the untaxed total.",
    )
    payment_lines = OneToMany(
        "Payment",
        related_name="financial_document",
        description="Payments Applied",
        clone=False,
    )
    reference = Char(
        max_length=255,
        description="Reference",
        searchable=True,
    )
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Terms and conditions displayed on printed document",
        # The company's default terms (Invoicing settings), whatever raised the document.
        calculate="compute_terms_conditions",
        store=True,
        readonly=False,
    )
    incoterm = ManyToOne(
        "Incoterm",
        related_name="financial_documents",
        description="Incoterm",
        hint="International commercial terms for delivery",
        on_delete="SET NULL",
    )
    entry = ManyToOne(
        "JournalEntry",
        related_name="invoices",
        description="Journal Entry",
        on_delete="SET NULL",  # Keep invoice if entry is deleted/cancelled
        clone=False,
    )
    recurring_entry = ManyToOne(
        "RecurringEntry",
        related_name="generated_documents",
        description="Recurring Entry",
        hint="The recurring schedule that generated this document.",
        on_delete="SET NULL",
        clone=False,
    )
    source_document = Char(
        max_length=50,
        description="Source",
        hint="The original document number this credit/debit note reverses",
        clone=False,
    )
    credit_reason = Char(
        max_length=255,
        description="Reason",
        hint="Why this credit note is issued — a returned item, a price corrected, a discount "
        "granted. Printed on it where the law asks for the explanation.",
        clone=False,
    )

    async def create(cls, records):
        """Auto-default the invoice & delivery addresses from the contact so EVERY
        document carries both — not only ones built through the interactive form's
        contact ui-effect, but also those created from the create-invoice wizard,
        recurring entries, demo/import, the portal, or the API. This is independent of
        the "Separate Invoice & Delivery Addresses" setting, which only controls whether
        the fields are shown — never whether they are stored."""
        for record in records:
            contact_val = record.get("contact")
            if contact_val and (not record.get("invoice_address") or not record.get("delivery_address")):
                contact = await cls._as_contact_record(contact_val)
                if contact:
                    invoice_addr, delivery_addr = await cls._resolve_customer_addresses(contact)
                    if not record.get("invoice_address"):
                        record["invoice_address"] = invoice_addr.id
                    if not record.get("delivery_address"):
                        record["delivery_address"] = delivery_addr.id

        # Resolve the document's exchange rate here rather than only in the form's
        # ui_effect, so a foreign-currency document raised from a sales order, purchase
        # order, return, subscription, recurring entry or the API books its journal
        # entry at the real rate instead of the field default of 1.0.
        await apply_create_rate(records, date_default=await company_today())

        return await super().create(records)

    async def update(cls, records, **vals):
        # The tax rule follows the contact as an editable compute, so it moves inside this
        # update without being one of its vals: compare before and after.
        rule_before = {r.id: r.tax_rule_id for r in records}
        result = await super().update(records, **vals)
        # Changing a draft document's currency or date through a write (import, API,
        # another module's workflow) must re-rate it the same way the form does.
        await apply_write_rate(cls, records, vals)
        # A DRAFT document's lines follow its tax rule (TaxRule.line_taxes). A posted one's
        # taxes are in the books; they change by credit note, never underneath the entry.
        TaxRule = get_model("TaxRule")
        for record in records:
            if record.tax_rule_id == rule_before.get(record.id) or record.state != "Draft":
                continue
            await record.fetch_related("lines", "tax_rule")
            await TaxRule.rederive_line_taxes(
                record.lines or [], record._tax_side(), record.tax_rule,
                variant_of=lambda line: line.product_id,
            )
        return result

    @Model.validate("supply_date", "supply_end_date")
    async def validate_supply_period(self):
        """A period has a start, and ends on or after it."""
        if not self.supply_end_date:
            return
        if not self.supply_date:
            raise ValidationError(t("A supply period needs its first day as the Supply Date."))
        if self.supply_end_date < self.supply_date:
            raise ValidationError(t("The supply period cannot end before it starts."))

    def _tax_side(self) -> str:
        """Which of a product's taxes this document charges: a bill or debit note the
        purchase taxes, everything else the sale taxes."""
        return "Purchase" if self.type in ("Vendor Bill", "Debit Note") else "Sale"

    @Model.ui_effect("tax_rule")
    async def on_tax_rule_change(self):
        """Show every line under the new rule before it is saved (update() does the same
        for every other path — see TaxRule.line_taxes)."""
        if self.state and self.state != "Draft":
            return
        await self.fetch_related("lines", "tax_rule")
        TaxRule = get_model("TaxRule")
        for line in self.lines or []:
            if not line.product_id:
                continue
            line.taxes = await TaxRule.line_taxes(line.product_id, self._tax_side(), self.tax_rule)
        # The line amounts and the totals follow the new taxes on their own.

    @Model.calculate("company")
    async def compute_currency(self):
        await self.fetch_related("company", "company__currency")
        for record in self:
            company = record.company
            if company is None:
                # Not yet chosen: the company it will default to.
                company = await get_user_company(record)
                if company:
                    await company.fetch_related("currency")
            record.currency = company.currency if company else None

    @Model.calculate("type", "company")
    async def compute_journal(self):
        """The company's journal for the document's side — Journal.resolve_default, once per
        (company, side) on the page."""
        await self.fetch_related("company")
        found = {}
        for record in self:
            key = (record.company_id, record._journal_type())
            if key not in found:
                found[key] = await record.get_journal_by_type()
            record.journal = found[key]

    @Model.calculate("company")
    async def compute_terms_conditions(self):
        """The company's default terms. A company with none set leaves what the document
        says alone."""
        CompanyConfig = get_model("CompanyConfig")
        defaults = {}
        for record in self:
            if not record.company_id:
                record.terms_conditions = None
                continue
            if record.company_id not in defaults:
                defaults[record.company_id] = await CompanyConfig.get_value(
                    "default_terms_conditions", record.company_id
                )
            record.terms_conditions = defaults[record.company_id] or record.terms_conditions

    @Model.ui_effect("contact")
    async def on_contact_change(self):
        """Addresses follow the contact on the form. (Payment terms and tax rule follow it
        on every path — editable computes — and the due date follows the terms through
        on_payment_terms_change.)"""
        if not self.contact:
            self.invoice_address = None
            self.delivery_address = None
            return

        # Default invoice/delivery addresses from the customer's address children
        await self._set_default_addresses()

    # The contact's terms. Editable computes (readonly=False): derived when a document is
    # raised without them, kept when somebody sets them, derived again when the contact
    # (or, for the tax rule, the company) changes.

    @Model.calculate("contact", "type", "company")
    async def compute_payment_terms(self):
        """The contact's terms for this side of the document (PaymentTerm.for_contact)."""
        PaymentTerm = get_model("PaymentTerm")
        for record in self:
            record.payment_terms = await PaymentTerm.for_contact(
                record.contact, record._tax_side(), record.company_id
            )

    @Model.calculate("payment_terms", "date")
    async def compute_due_date(self):
        for record in self:
            issued = record.date or await company_today(record.company_id)
            record.due_date = (
                await record.payment_terms.final_due_date(issued)
                if record.payment_terms
                else issued
            )

    @Model.calculate("contact", "delivery_address")
    async def compute_place_of_supply(self):
        TaxRule = get_model("TaxRule")
        for record in self:
            record.place_of_supply = (
                await TaxRule.supply_state(record.contact, record.delivery_address) if record.contact else None
            )

    @Model.calculate("contact", "company", "delivery_address", "place_of_supply")
    async def compute_tax_rule(self):
        TaxRule = get_model("TaxRule")
        for record in self:
            record.tax_rule = (
                await TaxRule.get_tax_rule(
                    record.contact, record.company, delivery=record.delivery_address,
                    state=record.place_of_supply,
                )
                if record.contact else None
            )

    @classmethod
    async def _as_contact_record(cls, value):
        """Normalize a create-vals `contact` value (an int id or an already-resolved
        Contact record — the seed loader passes a record, the UI/API an id) to a Contact
        record, or None if it can't be resolved."""
        if isinstance(value, int):
            return await get_model("Contact").filter(id=value).first()
        if isinstance(value, str):
            return None  # an unresolved identifier — nothing to look up
        return value  # already a Contact record

    @classmethod
    async def _resolve_customer_addresses(cls, contact):
        """The default `(invoice_address, delivery_address)` for a customer — resolved by
        Contact itself (own address book first, the related company's second, the contact
        as the last resort), so every document type defaults the same way."""
        return await contact.resolve_purpose_addresses()

    async def _set_default_addresses(self):
        """Set default invoice and delivery addresses from the contact (form ui-effect)."""
        if not self.contact:
            return

        await self.fetch_related("contact")
        invoice_addr, delivery_addr = await self._resolve_customer_addresses(self.contact)
        self.invoice_address = invoice_addr
        self.delivery_address = delivery_addr

    @Model.ui_effect("lines", "currency")
    async def update_line_currency(self):
        if self.currency and self.lines:
            for line in self.lines:
                line.currency = self.currency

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

    @Model.calculate("total_amount", "exchange_rate", "company")
    async def compute_company_currency_amount(self):
        """
        Compute total amount in company currency.
        Uses proper monetary rounding to match journal entry amounts.
        """
        for record in self:
            if record.total_amount and record.exchange_rate:
                # Get company currency rounding for proper monetary calculation
                await record.fetch_related("company__currency")
                company_rounding = 0.01  # Default
                if record.company and record.company.currency and record.company.currency.rounding:
                    company_rounding = record.company.currency.rounding

                # Use same rounding as post_document() for consistency
                record.amount_company_currency = round_float(
                    record.total_amount * record.exchange_rate, rounding=company_rounding
                )
            else:
                record.amount_company_currency = record.total_amount

    async def get_display_name(self):
        # `number` is EMPTY until the document is posted (see the field), so a draft has no
        # number to show. Two wrong answers were available and both shipped at some point:
        # returning the empty number leaves the breadcrumb, the record header and every
        # relation picker BLANK, and falling through to the base implementation labels the
        # draft with its row id — a bare integer that reads exactly like an invoice number
        # and is not one. Name it for what it is instead.
        for record in self:
            if record.number:
                record.display_name = record.number
            elif record.type:
                # `type` is a Selection whose stored values are already the readable labels
                # ("Customer Invoice", "Vendor Bill", …), so this reads correctly as-is.
                record.display_name = t("Draft {type}", type=record.type)
            else:
                record.display_name = t("Draft")

    def _journal_type(self):
        if self.type in ("Customer Invoice", "Credit Note"):
            return "Sale"
        if self.type in ("Vendor Bill", "Debit Note"):
            return "Purchase"
        return None

    async def get_journal_by_type(self):
        """The journal this document posts to unless somebody chooses: the company's (else
        the user's company's) journal for its side. Journal.resolve_default scopes to the
        company and never hands back another company's journal."""
        journal_type = self._journal_type()
        if not journal_type:
            return None
        company_id = self.company_id
        if not company_id:
            company = await get_user_company(self)
            company_id = company.id if company else None
        return await get_model("Journal").resolve_default(company_id, journal_type)

    @Model.calculate(
        "lines",
        "lines__quantity",
        "lines__unit_price",
        "lines__taxes",
        "lines__subtotal",
        "lines__total",
        "lines__display_type",
        "tax_rule",
        "entry",
        "entry__lines",
        "entry__lines__amount_residual",
        # What each match settled in the document's own currency (foreign_settled).
        "entry__lines__matched_debits__amount_currency",
        "entry__lines__matched_credits__amount_currency",
        "exchange_rate",
        "currency",
        "company",
    )
    async def compute_totals(self):
        """
        Compute totals for the invoice.
        total_due is derived from JEL amount_residual on receivable/payable lines.
        """
        # What each foreign document has had settled IN ITS OWN CURRENCY, read off what
        # settled it — one query for the page.
        await self.fetch_related("entry__lines__account", "company__currency")
        controls = {}
        for record in self:
            company_currency = record.company.currency if record.company else None
            # Only a FOREIGN document: in the company's own currency the residual is already
            # in the document's currency.
            if record.entry and record.currency_id and company_currency and record.currency_id != company_currency.id:
                controls[record.id] = [
                    line.id for line in (record.entry.lines or [])
                    if line.account and line.account.type in ("Receivable", "Payable")
                ]
        settled_foreign = await get_model("FinancialDocument").foreign_settled(controls)
        for record in self:
            total_amount = 0.0
            total_tax = 0.0

            # Sums of the lines' own rounded figures (Tax.compute_line) — what the lines
            # show, what posts, and what the order they came from totalled.
            rounding = (record.currency.rounding if record.currency else None) or 0.01
            for line in record.lines:
                if line.display_type != "Product":
                    continue
                total_amount += line.subtotal
                total_tax += line.total - line.subtotal
            record.subtotal = round_float(total_amount, rounding=rounding)
            record.total_tax = round_float(total_tax, rounding=rounding)
            record.total_amount = round_float(total_amount + total_tax, rounding=rounding)

            # Derive total_due from JEL amount_residual on receivable/payable lines.
            #
            # Those residuals are in COMPANY currency; this field is in the DOCUMENT's (it
            # is Monetary on `currency`, it is displayed beside `total_amount`, and every
            # consumer — the payment wizard's prefilled Amount Due, the credit-application
            # limits, "is this settled yet" — reads it as such). So undo the rate the
            # document was booked at. A document in the company's own currency has a rate of
            # 1.0 and is unaffected; a foreign-currency one was previously reporting the
            # sterling number under a euro symbol, which is what the payment wizard then
            # offered as the amount to pay.
            if record.entry:
                await record.fetch_related("entry__lines__account")
                control = [
                    line
                    for line in (record.entry.lines or [])
                    if line.account and line.account.type in ("Receivable", "Payable")
                ]
                residual = sum(abs(line.amount_residual) for line in control)
                booked = sum(abs(line.debit - line.credit) for line in control)
                rounding = record.currency.rounding if record.currency else 0.01
                # The share of the booked receivable still open, applied to the document's
                # own total: exact when nothing is paid and when everything is, where
                # dividing by the rate could leave a stray cent either way.
                if booked:
                    record.total_due = record.due_in_own_currency(
                        record.total_amount, residual, booked, rounding, settled_foreign.get(record.id)
                    )
                else:
                    rate = float(record.exchange_rate or 1.0) or 1.0
                    record.total_due = round_float(residual / rate, rounding=rounding)
            else:
                record.total_due = record.total_amount

            record.amount_paid = record.total_amount - record.total_due

    @Model.calculate("type", "subtotal", "lines", "lines__cost", "lines__quantity", "lines__display_type", "currency")
    async def compute_margin(self):
        await self.fetch_related("currency", "lines")
        for record in self:
            if record.type not in ("Customer Invoice", "Credit Note"):
                record.total_cost = 0.0
                record.margin = 0.0
                record.margin_percent = 0.0
                continue
            rounding = (record.currency.rounding if record.currency else None) or 0.01
            total_cost = sum(
                line.cost * line.quantity
                for line in record.lines or []
                if line.display_type == "Product"
            )
            record.total_cost = round_float(total_cost, rounding=rounding)
            record.margin = round_float(record.subtotal - total_cost, rounding=rounding)
            record.margin_percent = (
                round(record.margin / record.subtotal * 100, 2) if record.subtotal else 0.0
            )

    def due_in_own_currency(cls, total_amount, residual, booked, rounding, settled=None):
        """What a document still owes in ITS OWN currency, from its control lines' residual
        and booked value (both in the company's) — THE answer the form shows and every
        settlement closes against (Reconciliation.clearance).

        What was paid is rounded first and subtracted from the total: the total less what
        was paid, as the customer reckons it. Taking the open SHARE of the total and rounding
        that instead lands on half a cent whenever exactly half was paid — 4,645.17 paid
        2,322.59 showed 2,322.59 still due (the half 2,322.585, rounded up), so paying what
        the form said overpaid the invoice by a cent, left on the customer for good."""
        if not booked:
            return round_float(total_amount, rounding=rounding)
        if not residual:
            return 0.0
        if settled is not None:
            # Read in the document's own currency off what settled it (foreign_settled): the
            # company-currency share can be a cent off — at a rate below 1, one cent of the
            # company's is more than half a cent of the document's (109.36 at 0.925461 paid
            # 54.68 showed 54.69 still due).
            return round_float(total_amount - round_float(settled, rounding=rounding), rounding=rounding)
        paid = round_float(total_amount * (booked - residual) / booked, rounding=rounding)
        return round_float(total_amount - paid, rounding=rounding)

    async def foreign_settled(cls, controls):
        """{document id: what has been settled on it, in ITS OWN currency, or None} for
        `controls` = {document id: [control line ids]} — the sum of what each match on those
        lines settled in the document's currency (`Reconciliation.amount_currency`, recorded
        by the settlement that made it). None when any match did not record it: that
        document falls back to the company-currency share."""
        line_doc = {lid: doc_id for doc_id, ids in controls.items() for lid in ids}
        result = {doc_id: 0.0 for doc_id in controls}
        if not line_doc:
            return result
        with elevate():
            matches = await get_model("Reconciliation").filter(
                Q(debit_line__in=list(line_doc)) | Q(credit_line__in=list(line_doc))
            ).all()
        for match in matches:
            doc_id = line_doc.get(match.debit_line_id) or line_doc.get(match.credit_line_id)
            if doc_id is None or result.get(doc_id) is None:
                continue
            if match.amount_currency is None:
                result[doc_id] = None
                continue
            result[doc_id] += abs(float(match.amount_currency))
        return result
        with elevate():
            matches = await get_model("Reconciliation").filter(
                Q(debit_line__in=list(line_doc)) | Q(credit_line__in=list(line_doc))
            ).prefetch_related("debit_line", "credit_line").all()
        for match in matches:
            for own, other in ((match.debit_line, match.credit_line), (match.credit_line, match.debit_line)):
                doc_id = line_doc.get(own.id) if own else None
                if doc_id is None or result.get(doc_id) is None or other is None or other.id in line_doc:
                    continue
                foreign = abs(float(other.amount_currency or 0.0))
                if not foreign:
                    continue  # an exchange-difference leg: a valuation, no money
                currency_id, rate, company_step, _ids = controls[doc_id]
                valued = round_float(foreign * rate, rounding=company_step)
                if other.currency_id != currency_id or valued <= 0:
                    result[doc_id] = None
                    continue
                result[doc_id] += foreign * min(1.0, float(match.amount) / valued)
        return result
        Reconciliation = get_model("Reconciliation")
        with elevate():
            matches = await Reconciliation.filter(
                Q(debit_line__in=list(line_doc)) | Q(credit_line__in=list(line_doc))
            ).prefetch_related("debit_line", "credit_line").all()
            others = {
                (m.credit_line_id if m.debit_line_id in line_doc else m.debit_line_id)
                for m in matches
            } - set(line_doc)
            # What of each counterpart was cleared by valuation legs (no foreign amount).
            valuation = {}
            if others:
                for m in await Reconciliation.filter(
                    Q(debit_line__in=list(others)) | Q(credit_line__in=list(others))
                ).prefetch_related("debit_line", "credit_line").all():
                    for mine, partner in ((m.debit_line, m.credit_line), (m.credit_line, m.debit_line)):
                        if mine and partner and mine.id in others and not float(partner.amount_currency or 0.0):
                            valuation[mine.id] = valuation.get(mine.id, 0.0) + float(m.amount)
        for match in matches:
            for own, other in ((match.debit_line, match.credit_line), (match.credit_line, match.debit_line)):
                doc_id = line_doc.get(own.id) if own else None
                if doc_id is None or result.get(doc_id) is None or other is None or other.id in line_doc:
                    continue
                foreign = abs(float(other.amount_currency or 0.0))
                if not foreign:
                    continue  # an exchange-difference leg: a valuation, no money
                moved = abs(float(other.debit) - float(other.credit)) - valuation.get(other.id, 0.0)
                if other.currency_id != controls[doc_id][0] or moved <= 0:
                    result[doc_id] = None
                    continue
                result[doc_id] += foreign * min(1.0, float(match.amount) / moved)
        return result
        with elevate():
            matches = await get_model("Reconciliation").filter(
                Q(debit_line__in=list(line_doc)) | Q(credit_line__in=list(line_doc))
            ).prefetch_related("debit_line", "credit_line").all()
        for match in matches:
            for own, other in ((match.debit_line, match.credit_line), (match.credit_line, match.debit_line)):
                doc_id = line_doc.get(own.id) if own else None
                if doc_id is None or result.get(doc_id) is None or other is None or other.id in line_doc:
                    continue
                balance = abs(float(other.debit) - float(other.credit))
                foreign = abs(float(other.amount_currency or 0.0))
                if not foreign:
                    continue  # an exchange-difference leg: a valuation, no money
                if other.currency_id != controls[doc_id][0] or not balance:
                    result[doc_id] = None
                    continue
                result[doc_id] += foreign * float(match.amount) / balance
        return result

    @Model.calculate("total_due", "total_amount", "state", "currency")
    async def compute_payment_status(self):
        """
        Compute the payment status of the document.
        - Unpaid: No payments received (total_due == total_amount)
        - Partially Paid: Some payments received but balance remains
        - Paid: Fully paid (total_due <= 0)
        Only applies to Posted documents; Draft/Cancelled are always Unpaid.
        """
        # "Settled" is the one answer every report reads (`money_is_zero`), in the
        # document's own currency — the currency `total_due` is stated in.
        for record in self:
            if record.state != "Posted":
                record.payment_status = "Unpaid"
            elif money_is_zero(record.total_due, record.currency):
                record.payment_status = "Paid"
            elif (record.total_amount) > record.total_due:
                record.payment_status = "Partially Paid"
            else:
                record.payment_status = "Unpaid"

    @Model.calculate("payment_status", "state", "type")
    async def compute_balance_status(self):
        """`payment_status` in the words of the document's kind: a credit (or debit) note's
        open amount is credit available, and once used it is settled — applied to an invoice
        or refunded. Blank until posted: a draft has no balance yet."""
        credit_words = {"Unpaid": "Credit Available", "Partially Paid": "Partially Settled", "Paid": "Settled"}
        for record in self:
            if record.state != "Posted":
                record.balance_status = None
            elif record.type in ("Credit Note", "Debit Note"):
                record.balance_status = credit_words[record.payment_status]
            else:
                record.balance_status = record.payment_status

    async def _numbering_sequence(cls, field_name: str, spec: dict, record=None):
        """A credit or debit note numbers from its journal's REVERSAL series.

        Which series applies is a decision about the document — its type — not something
        a path from the record can express, so it is made here. Falls back to the journal's
        normal series when no reversal series is configured, which is what a company that
        numbers its reversals in the same run wants.
        """
        if field_name == "number":
            doc_type = await cls.numbering_field(record, "type")
            journal = await cls.numbering_field(record, "journal")
            if journal is not None and doc_type in ("Credit Note", "Debit Note"):
                await journal.fetch_related(
                    "reversal_numbering_sequence", "numbering_sequence"
                )
                return (
                    journal.reversal_numbering_sequence or journal.numbering_sequence
                )
        return await super()._numbering_sequence(field_name, spec, record)

    async def post(self):
        """
        Post the invoice, moving it from draft to posted state.
        """
        # Single consolidated fetch for ALL required relations upfront
        # This includes everything needed by _validate_accounts_for_posting and post_document
        await self.fetch_related(
            "lines",
            "lines__account",
            "lines__account__companies",
            "lines__taxes",
            "lines__taxes__distribution_lines",
            "lines__taxes__distribution_lines__account",
            "lines__taxes__distribution_lines__refund_account",
            # What each line sold — read by the regime's HS-code check and by posting (a tax
            # line's supply type).
            "lines__product",
            "lines__product__product",
            "contact",
            "journal",
            "journal__default_account",
            "journal__default_account__companies",
            "journal__numbering_sequence",
            "journal__reversal_numbering_sequence",
            "company",
            "company__currency",
            "currency",
            "payment_terms",
            "payment_terms__lines",
        )

        if self.state != "Draft":
            raise UserError("Only documents in draft stage can be posted.")
        if not self.lines:
            raise UserError("The document must have at least one line.")

        # Check credit limit for customer invoices/debit notes
        if self.type in ["Customer Invoice", "Debit Note"]:
            if self.contact:
                credit_check = await self.contact.check_credit_limit(self.total_amount)
                if credit_check["on_hold"]:
                    raise UserError(credit_check["message"])

        # Validate all required accounts exist before posting
        await self._validate_accounts_for_posting()
        # And that the invoice says what the seller's country requires it to say.
        await self._validate_regime_for_posting()
        await self._validate_treatments_for_posting()
        self._validate_customs_values_for_posting()

        # Posting produces the double-entry GL records (JournalEntry/Line), which are
        # system-maintained and granted to invoicing_admin only. A billing user
        # (invoicing_user) is authorized to post the document itself but must not hold
        # direct GL-write rights, so the ledger side of posting runs as a system op.
        with elevate():
            await self.post_document()
        await self._settle_against_reversed()

    async def _settle_against_reversed(self):
        """Set a just-posted reversal against the document it reverses, as far as both are open.

        A reversal (`action_create_reversal`) takes back what its original billed, so it is the
        original's settlement: left apart, the cancelled invoice still read as owed and its
        credit note as unused credit, and reminders chased the customer for both. A full
        reversal of an unpaid invoice closes both; a partial one (lines removed or reduced
        before posting) closes what it covers and leaves the rest of the invoice owed; an
        invoice already partly paid takes what it still owes and the rest of the note stays
        available as credit.

        Only a note whose lines reverse ONE document (`reversed_line`), of the matching type,
        for the same contact and in the same currency — a note edited onto another customer
        or currency is left for the user to apply. Uses the same application as the Apply
        Credit button (`ApplyCreditWizard`), so the books show one kind of settlement.
        """
        if self.type not in _REVERSAL_TYPE.values():
            return
        Line = get_model("FinancialDocumentLine")
        reversed_ids = [l.reversed_line_id for l in await Line.filter(financial_document=self.id).all()
                        if l.reversed_line_id]
        if not reversed_ids:
            return
        source_ids = {l.financial_document_id for l in await Line.filter(id__in=reversed_ids).all()}
        if len(source_ids) != 1:
            return
        FinancialDocument = get_model("FinancialDocument")
        source = await FinancialDocument.filter(id=next(iter(source_ids))).prefetch_related("currency").first()
        note = await FinancialDocument.filter(id=self.id).prefetch_related("currency").first()
        if (source is None or _REVERSAL_TYPE.get(source.type) != note.type or source.state != "Posted"
                or source.contact_id != note.contact_id or source.currency_id != note.currency_id):
            return
        amount = min(float(source.total_due), float(note.total_due))
        if amount <= 0 or money_is_zero(amount, source.currency):
            return
        wizard = await get_model("ApplyCreditWizard").new({
            "target_document": source.id,
            "credit_document": note.id,
            "amount": amount,
            "currency": source.currency_id,
        })
        await wizard.action_confirm()

    async def _validate_accounts_for_posting(self):
        """
        Validate that all required accounts exist and belong to the document's company
        before creating journal entries. This prevents partial posting failures and
        ensures multi-company data isolation.

        Note: Assumes parent relations (journal, company, lines) are already fetched by post().
        """
        # Only fetch what might not be loaded yet
        if self.journal and self.journal.default_account:
            await self.journal.default_account.fetch_related("companies")

        # Check journal default account
        if not self.journal:
            raise UserError("Journal is required to post this document.")
        if not self.journal.default_account:
            raise UserError(t("Journal '{journal}' must have a default account configured.", journal=self.journal.display_name))

        # Validate journal's default account is available for this company
        if self.journal.default_account.companies:
            company_ids = [c.id for c in self.journal.default_account.companies]
            if self.company.id not in company_ids:
                raise UserError(
                    t(
                        "Journal account '{code}' is not available "
                        "for company '{company}'. Please select a different journal.",
                        code=self.journal.default_account.code,
                        company=self.company.display_name,
                    )
                )

        # Lines and their relations are already prefetched by post()
        env = env_ctx.get()

        # Check line accounts and taxes (skip Section/Note lines)
        for idx, line in enumerate(self.lines, 1):
            if line.display_type != "Product":
                continue
            if not line.account:
                # No account on the line — resolve the income/expense role (its mapping →
                # chart fallback). Only a genuinely unconfigured chart reaches
                # resolve_role's clear "Map Key Accounts" error, so a normal company posts
                # without any manual setup.
                if self.type in ["Customer Invoice", "Credit Note"]:
                    role = "default_income"
                else:
                    role = "default_expense"

                line.account = await get_model("Account").resolve_role(
                    role, company_id=self.company.id
                )
                await line.save()
                # post() prefetched the companies of the accounts the lines HAD; this one
                # was just resolved. Unloaded, the company check below read its companies
                # as "none" and was skipped.
                await line.account.fetch_related("companies")

            # Validate line account is available for this company
            if line.account.companies:
                company_ids = [c.id for c in line.account.companies]
                if self.company.id not in company_ids:
                    raise UserError(
                        t(
                            "Account '{code} - {name}' on line {idx} "
                            "is not available for company '{company}'.",
                            code=line.account.code,
                            name=line.account.name,
                            idx=idx,
                            company=self.company.display_name,
                        )
                    )

            # Validate tax distribution lines exist
            if line.taxes:
                for tax in line.taxes:
                    if not tax.distribution_lines:
                        raise UserError(t("Tax '{name}' must have distribution lines configured.", name=tax.name))

    def cited_invoices(cls, numbers) -> str:
        """The Source a credit note the system raises states: the numbers of the invoices it
        corrects, in order, as many as the field holds. Every regime that asks a credit note
        to cite its invoice accepts a list (a return can span several invoices); one that
        would overflow keeps the first numbers whole rather than cut one in half."""
        cited, length = [], 0
        for number in dict.fromkeys(n.strip() for n in numbers if n and n.strip()):
            extra = len(number) + (2 if cited else 0)
            if length + extra > 50:
                break
            cited.append(number)
            length += extra
        return ", ".join(cited)

    def _is_issued_document(self) -> bool:
        """Whether WE issue this document — a customer invoice or credit note. A vendor bill
        and its debit note are issued by the vendor, under the vendor's country's rules, so
        no regime of ours applies to them."""
        return self.type in ("Customer Invoice", "Credit Note")

    async def invoice_regime(self):
        """The invoicing regime that governs this document — the issuing company's country's
        — or None: a document we do not issue, or a country without one."""
        if not self._is_issued_document():
            return None
        await self.fetch_related("company")
        if not (self.company and self.company.country_id):
            return None
        regimes = await get_model("InvoiceRegime").for_countries([self.company.country_id])
        return regimes.get(self.company.country_id)

    async def _validate_regime_for_posting(self):
        """Refuse to post what would be unlawful to issue under the company's regime.

        Only what the regime declares mandatory, and only what is knowable from our own data:
        the seller's own identifiers, and the product classification the lines need. Each is
        a field the user can fill in on the spot — never a rule they cannot meet."""
        regime = await self.invoice_regime()
        if regime is None:
            return
        company = self.company
        await self.fetch_related("currency")
        charges_tax = any(line.taxes for line in (self.lines or []) if line.display_type == "Product") and not money_is_zero(
            self.total_tax, self.currency
        )
        # Either registration states the seller: where a country has two (the German
        # USt-IdNr. and Steuernummer), the law accepts either one on the invoice.
        has_tax_id = bool((company.tax_number or "").strip() or (company.local_tax_number or "").strip())
        if regime.require_seller_tax_id and charges_tax and not has_tax_id:
            raise UserError(
                t(
                    "This invoice charges tax, so it must state {company}'s {label}. "
                    "Add it to the company's Tax ID before posting.",
                    company=company.display_name,
                    label=regime.tax_id_label or t("Tax ID"),
                )
            )
        if regime.require_company_registry and not (company.company_registry or "").strip():
            await regime.fetch_related("country")
            raise UserError(
                t(
                    "Invoices issued in {country} must state the company's {label}. "
                    "Add it to {company}'s Company Registry before posting.",
                    country=regime.country.name,
                    label=regime.registry_label or t("Company Registry"),
                    company=company.display_name,
                )
            )
        # Every business has a legal form — a sole trader's too (EI, e.K.) — so where the law
        # asks for it a blank is always an omission. Share capital and managing directors are
        # NOT checked: a sole trader has neither, so their blank is a fact, not a gap.
        if regime.show_legal_form and not (company.legal_form or "").strip():
            await regime.fetch_related("country")
            raise UserError(
                t(
                    "Invoices issued in {country} must state the company's legal form. "
                    "Add it to {company}'s Legal Form before posting.",
                    country=regime.country.name,
                    company=company.display_name,
                )
            )
        # A registry number is meaningless without the registry that issued it; a business
        # with no registration states neither (and require_company_registry decides that).
        if (
            regime.show_registry_authority
            and (company.company_registry or "").strip()
            and not (company.registry_authority or "").strip()
        ):
            await regime.fetch_related("country")
            raise UserError(
                t(
                    "Invoices issued in {country} must name the registry that holds the "
                    "company's {label}. Add it to {company}'s Registered At before posting.",
                    country=regime.country.name,
                    label=regime.registry_label or t("Company Registry"),
                    company=company.display_name,
                )
            )
        if regime.hs_code_on_lines == "Required":
            await self.fetch_related("lines__product", "lines__product__product")
            missing = []
            for line in self.lines or []:
                if line.display_type != "Product" or not line.product:
                    continue
                template = line.product.product
                if template and not (template.hs_code or "").strip():
                    name = line.product.display_name or template.name
                    if name not in missing:
                        missing.append(name)
            if missing:
                raise UserError(
                    t_plural(
                        "Add the {label} to this product before posting: {products}.",
                        "Add the {label} to these products before posting: {products}.",
                        count=len(missing),
                        label=regime.hs_code_label or t("HS Code"),
                        products=summarize_list(missing),
                    )
                )

        if self.type == "Credit Note":
            # Stating the correction means stating both what it corrects and why.
            correction = regime.credit_note_states_correction
            if (regime.credit_note_cites_invoice or correction) and not (self.source_document or "").strip():
                raise UserError(t(
                    "A credit note must identify the invoice it corrects. Enter that invoice's "
                    "number as the Source before posting."
                ))
            if (regime.credit_note_states_reason or correction) and not (self.credit_reason or "").strip():
                raise UserError(t("A credit note must say why it is issued. Enter the Reason before posting."))

        if regime.show_place_of_supply and self._is_issued_document() and not self.place_of_supply_id:
            buyer = self.contact  # loaded by post(), with everything the later checks read
            if buyer is not None and buyer.country_id == regime.country_id:
                raise UserError(t(
                    "Set the Place of Supply before posting: {customer} has no state, and it "
                    "decides which taxes this invoice charges.",
                    customer=buyer.display_name,
                ))

    def _validate_customs_values_for_posting(self):
        """Refuse a Customs Value that nothing would read: it is levied on only by import
        VAT, so one on a line without such a tax — or on an invoice we issue — would post as
        if it had never been entered."""
        for line in self.lines or []:
            if line.display_type != "Product" or line.customs_value is None:
                continue
            label = line.description or (line.product.display_name if line.product_id else "")
            if self._is_issued_document():
                raise UserError(t(
                    "The line \"{line}\" has a Customs Value, which only a bill for imported "
                    "goods uses. Clear it before posting.",
                    line=label,
                ))
            if line.customs_value < 0:
                raise UserError(t(
                    "The Customs Value of \"{line}\" is negative. Enter the value on the "
                    "customs declaration.",
                    line=label,
                ))
            if not any(tax.levied_on_customs_value for tax in (line.taxes or [])):
                raise UserError(t(
                    "The line \"{line}\" has a Customs Value but no import VAT levied on it. "
                    "Add the import tax, or clear the Customs Value.",
                    line=label,
                ))

    # The treatments under which the BUYER accounts for the tax. They are lawful only between
    # two registered businesses, and the two VAT numbers are what make them so — an
    # intra-community supply without the customer's number is simply a domestic sale
    # charged no VAT.
    _BUYER_ACCOUNTS_TREATMENTS = ("Intra-Community Supply", "Reverse Charge")

    async def _validate_treatments_for_posting(self):
        """Refuse to issue an invoice whose tax treatment needs VAT numbers it does not have.

        Read from the taxes on the lines, so it holds whichever way the tax got there — a
        tax rule, a product default, a hand-picked tax — and in every country that uses the
        treatment, with or without an invoicing regime."""
        if not self._is_issued_document():
            return
        treatments = {
            tax.vat_category
            for line in (self.lines or [])
            if line.display_type == "Product"
            for tax in (line.taxes or [])
            if tax.vat_category in self._BUYER_ACCOUNTS_TREATMENTS
        }
        if not treatments:
            return
        await self.fetch_related("company", "contact", "contact__parent", "contact__country")
        commercial = self.contact.parent or self.contact
        if not (commercial.tax_number or self.contact.tax_number or "").strip():
            buyer_country = self.contact.country_id or commercial.country_id
            regimes = await get_model("InvoiceRegime").for_countries([buyer_country])
            regime = regimes.get(buyer_country)
            raise UserError(t(
                "This invoice applies {treatment}, which is only possible for a customer "
                "registered for VAT. Add {customer}'s {label} before posting.",
                treatment=sorted(treatments)[0],
                customer=commercial.display_name,
                label=(regime.tax_id_label if regime and regime.tax_id_label else t("Tax ID")),
            ))
        if not (self.company.tax_number or "").strip():
            regime = await self.invoice_regime()
            raise UserError(t(
                "This invoice applies {treatment}, so it must state {company}'s own VAT "
                "number. Add it to the company's {label} before posting.",
                treatment=sorted(treatments)[0],
                company=self.company.display_name,
                label=(regime.tax_id_label if regime and regime.tax_id_label else t("Tax ID")),
            ))

    async def tax_in_company_currency(self, booked_only=False):
        """The document's tax in the COMPANY's currency — the one answer to "how much tax,
        in our own money?", which several regimes require a foreign-currency invoice to
        state and some e-invoice formats carry.

        A document in the company's currency states its own tax total. A foreign one that is
        posted states the tax its journal entry BOOKED — the figure in the books and on the
        tax return, not the document's total re-multiplied, which can differ by the rounding
        of each line. A foreign draft has booked nothing yet: its tax converted at the
        document's rate, or None when `booked_only` asks for the booked figure alone.
        """
        await self.fetch_related("currency", "company", "company__currency", "entry", "entry__lines")
        company_currency = self.company.currency if self.company else None
        if not company_currency or not self.currency or self.currency.id == company_currency.id:
            return self.total_tax
        if self.state == "Posted" and self.entry:
            booked = sum(line.credit - line.debit for line in (self.entry.lines or []) if line.tax_id)
            return round_float(abs(booked), rounding=company_currency.rounding or 0.01)
        if booked_only:
            return None
        return round_float(
            (self.total_tax) * (self.exchange_rate or 1.0), rounding=company_currency.rounding or 0.01
        )

    async def post_document(self):
        """
        Post the journal entry for the document based on its type.
        Handles: Customer Invoice, Vendor Bill, Credit Note, Debit Note.

        Multi-currency handling:
        - Journal entry lines store debit/credit in COMPANY BASE CURRENCY
        - amount_currency stores the original document currency amount
        - Exchange rate from document is used for conversion

        Note: All relations are already prefetched by post() - no additional fetches needed.
        """
        # Resolve accounting contact: use parent company for Person contacts
        # This ensures receivable/payable balances aggregate at the company level
        await self.contact.fetch_related("parent")
        if self.contact.parent and self.contact.entity_type == "Person":
            accounting_contact_id = self.contact.parent.id
        else:
            accounting_contact_id = self.contact.id

        record_rounding = self.currency.rounding or 0.01  # Record currency rounding
        company_currency = self.company.currency
        company_rounding = company_currency.rounding if company_currency else 0.01

        # Exchange rate: 1 unit of document currency = X units of company currency
        exchange_rate = self.exchange_rate or 1.0

        # Check if this is a multi-currency transaction
        is_multi_currency = company_currency and self.currency and self.currency.id != company_currency.id
        # A foreign document needs a real rate. A rate of 0 (typed, or sent through the
        # API) used to post at parity as if it were 1.
        if is_multi_currency and not (self.exchange_rate and self.exchange_rate > 0):
            raise UserError(t("A document in another currency needs an exchange rate above zero to post."))

        if not self.journal:
            raise UserError("Journal is required to post this document.")

        # The number is earned HERE, at posting — an abandoned draft never spends one.
        # `assign_number` reads `_numbering` and does nothing when the document already
        # carries a number, so reposting a cancelled invoice keeps the one it was issued.
        await self.assign_number("number")

        default_account = self.journal.default_account

        if not default_account:
            raise UserError("The journal must have a default account.")

        # Determine record type (Customer Invoice, Vendor Bill, Credit Note, Debit Note)
        record_type = self.type

        # Define a mapping for record types to their respective accounts and debit/credit rules
        record_mapping = {
            "Customer Invoice": {"account": default_account, "debit": "debit", "credit": "credit"},
            "Credit Note": {"account": default_account, "debit": "credit", "credit": "debit"},  # Reversed
            "Vendor Bill": {"account": default_account, "debit": "credit", "credit": "debit"},  # Payable
            "Debit Note": {"account": default_account, "debit": "debit", "credit": "credit"},  # Reversed
        }

        # Ensure the record type is valid
        if record_type not in record_mapping:
            raise UserError(t("Unsupported document type: {record_type}", record_type=record_type))

        # Fetch the mapped values dynamically
        mapping = record_mapping[record_type]
        receivable_payable_account = mapping["account"]
        debit_credit_key = (mapping["debit"], mapping["credit"])

        # Determine if we should use refund tax accounts
        # Credit Note (to customer): Reduces what customer owes, reduces revenue - use refund accounts
        # Debit Note (from vendor): Increases what we owe vendor - use normal purchase accounts (not refund)
        is_refund = record_type == "Credit Note"
        # Prepare journal entry values (create in Draft state first)
        # currency = document currency (for reference)
        # company/company_currency derived from journal via related_field
        # NO number — the entry takes its own from its journal's ENTRY series when it
        # posts (see JournalEntry._numbering_sequence). Stamping the document's number
        # here put one number in two tables, each with its own unique constraint on it,
        # so "which numbers has this series spent?" had no single table to ask; and it
        # left the entry unable to earn a number of its own, because `assign_number`
        # returns early when the column is already filled. The document is named on the
        # reference, carried on every line's label, and linked by `entry`.
        journal_vals = {
            "date": self.date,
            "journal": self.journal.id,
            "state": "Draft",
            "reference": self.number,
            "currency": self.currency,
        }

        # Create the journal entry in Draft state
        journal_entry = await get_model("JournalEntry").create(**journal_vals)

        lines = []
        # Round total in record currency
        rounded_record_total = round_float(self.total_amount, rounding=record_rounding)
        # Convert to company currency and round
        rounded_company_total = round_float(rounded_record_total * exchange_rate, rounding=company_rounding)

        # Tax totals in record currency, keyed by (account, tax_id) so each tax
        # line carries its own tax FK + taxable base (for tax-return reporting).
        # value = {"amount": ..., "base": ..., "name": ...}
        tax_totals_record = {}
        counterpart_entries = []
        # Record-currency total of the counterpart side, accumulated SIGNED as the
        # entries are built. A negative line (a down payment netted off the final
        # invoice) must reduce the receivable, not inflate it.
        sum_counterparts_record = 0.0

        # Lines and their relations are already prefetched by post()
        env = env_ctx.get()
        Tax = get_model("Tax")

        # Resolve the tax rule once for account/tax mapping; the lines' products say what
        # each taxed line sold (a tax line's supply type).
        await self.fetch_related("tax_rule", "lines__product", "lines__product__product")
        tax_rule = self.tax_rule

        # A line with no product (a down payment deducted, freight, a hand-written charge)
        # belongs to the supply it is billed with: on a document selling one kind only, it is
        # that kind — a down payment released off a sale of goods reduces the goods. On a
        # mixed document it is left unsaid.
        kinds = {
            line.product.product.supply_type
            for line in self.lines
            if line.display_type == "Product" and line.product_id and line.product.product
        }
        document_supply_type = next(iter(kinds)) if len(kinds) == 1 else None

        # Process Sales/Purchase and Tax Accounts per Line (skip Section/Note)
        for line in self.lines:
            if line.display_type != "Product":
                continue
            # Use the already-computed subtotal (stored field)
            line_record_amount = round_float(line.subtotal, rounding=record_rounding)
            line_company_amount = round_float(line_record_amount * exchange_rate, rounding=company_rounding)

            # Apply tax-rule account mapping (e.g. domestic revenue
            # account → export revenue account) for this customer's location.
            line_account = line.account
            if tax_rule:
                line_account = await tax_rule.map_account(line.account)

            counterpart_entries.append(
                {
                    "entry": journal_entry.id,
                    "account": line_account.id,
                    debit_credit_key[1]: line_company_amount,
                    debit_credit_key[0]: 0.0,
                    "contact": accounting_contact_id,
                    "label": line.description,
                    "currency": self.currency.id if self.currency else None,
                    "amount_currency": -line_record_amount if debit_credit_key[1] == "credit" else line_record_amount,
                }
            )
            sum_counterparts_record += line_record_amount

            # Compute and track taxes. The line's stored taxes are the applied ones — the
            # document's rule was applied when they were derived (TaxRule.line_taxes) — so
            # what posts is what the line shows and the totals charge. compute_tax fetches
            # each tax's distribution lines itself.
            line_taxes = list(line.taxes or [])
            if line_taxes:
                # What posts is the line's own rounded tax (Tax.compute_line), split over
                # its taxes and accounts so the parts add up to it exactly — re-levying on
                # the rounded net could post a cent the line, the total and the customer's
                # balance never showed.
                line_tax = round_float((line.total) - (line.subtotal), rounding=record_rounding)
                # Import VAT levied on the customs value is worked out on that value, which
                # the declaration states in the company's currency — so it is levied, rounded
                # and booked in that currency directly, and the return, the ledger and the
                # customs payment agree to the last fils. Being self-assessed it is not in the
                # line's charged `tax`, so the rest of the line splits exactly as before.
                on_customs = (
                    [tax for tax in line_taxes if tax.levied_on_customs_value]
                    if line.customs_value is not None else []
                )
                on_customs_ids = {tax.id for tax in on_customs}
                on_line = [tax for tax in line_taxes if tax.id not in on_customs_ids]
                split = [
                    (tax_line, False)
                    for tax_line in await Tax.split_tax(
                        on_line, line_record_amount, line_tax, currency=self.currency,
                        is_refund=is_refund, company_id=self.company.id,
                    )
                ]
                if on_customs:
                    split += [
                        (tax_line, True)
                        for tax_line in await Tax.split_tax(
                            on_customs, line.customs_value, 0.0, currency=company_currency,
                            is_refund=is_refund, company_id=self.company.id,
                        )
                    ]
                # What the taxed line sold, so the tax line can say it: a return that reports
                # goods and services apart (the EU One-Stop Shop return) reads it off the
                # ledger instead of re-deriving it from the document lines.
                template = line.product.product if line.product_id else None
                supply_type = template.supply_type if template else document_supply_type
                for tax_line, in_company_currency in split:
                    tax_record_amount = tax_line["amount"]
                    tax_base_amount = tax_line["base"]
                    # Keyed by side as well: a self-assessed tax books its recoverable and its
                    # owed halves under one tax, and they must stay two lines for the return.
                    # And by currency: a customs-valued bucket holds company-currency figures.
                    tax_key = (
                        tax_line["account"], tax_line["tax_id"], tax_line["tax_side"], supply_type,
                        in_company_currency,
                    )
                    bucket = tax_totals_record.get(tax_key)
                    if bucket is None:
                        bucket = {"amount": 0.0, "base": 0.0, "name": tax_line["display"]}
                        tax_totals_record[tax_key] = bucket
                    bucket["amount"] += tax_record_amount
                    bucket["base"] += tax_base_amount

        # Create tax entries
        for (tax_account, tax_id, tax_side, supply_type, in_company_currency), bucket in tax_totals_record.items():
            if in_company_currency:
                # Levied on the customs value: the company figures are the answer, and the
                # document-currency amount is derived from them, not the other way round.
                rounded_tax_company = round_float(bucket["amount"], rounding=company_rounding)
                rounded_base_company = round_float(bucket["base"], rounding=company_rounding)
                rounded_tax_record = round_float(rounded_tax_company / exchange_rate, rounding=record_rounding)
            else:
                rounded_tax_record = round_float(bucket["amount"], rounding=record_rounding)
                rounded_tax_company = round_float(rounded_tax_record * exchange_rate, rounding=company_rounding)
                rounded_base_company = round_float(bucket["base"] * exchange_rate, rounding=company_rounding)
            if not tax_account:
                raise UserError(t(
                    "The tax '{tax}' has no account to book the tax owed to. Set its Owed Tax "
                    "Account, or the company's tax payable account.",
                    tax=bucket["name"],
                ))

            counterpart_entries.append(
                {
                    "entry": journal_entry.id,
                    "account": tax_account,
                    # Negative for the owed half of a self-assessed tax — the mirror of its
                    # recoverable half, moved to the opposite column with every other
                    # negative line below.
                    debit_credit_key[1]: rounded_tax_company,
                    debit_credit_key[0]: 0.0,
                    # Which side of the return this is, when the journal cannot say it: the
                    # owed half of a self-assessed purchase tax is tax owed, like a sale's.
                    "tax_side": tax_side,
                    "supply_type": supply_type,
                    "contact": accounting_contact_id,
                    "label": bucket["name"],
                    "currency": self.currency.id if self.currency else None,
                    "amount_currency": -rounded_tax_record if debit_credit_key[1] == "credit" else rounded_tax_record,
                    # Tax-return linkage: which tax this line is, and the base it taxed —
                    # negative on a credit or debit note, which takes that base back off
                    # the period's taxable sales or purchases.
                    "tax": tax_id,
                    "tax_base": -rounded_base_company if record_type in ("Credit Note", "Debit Note") else rounded_base_company,
                }
            )
            sum_counterparts_record += rounded_tax_record

        # Sum of all counterpart entries (revenue + tax lines)
        # This becomes the receivable/payable amount - guarantees balance by construction
        sum_counterparts_company = round_float(
            sum(e.get(debit_credit_key[1], 0) for e in counterpart_entries), rounding=company_rounding
        )
        sum_counterparts_record = round_float(sum_counterparts_record, rounding=record_rounding)

        # The receivable is the document's total converted ONCE. Each counterpart line was
        # converted and rounded on its own, so their sum can drift a cent from that — and
        # a receivable a cent above the converted total made a freshly posted foreign
        # invoice show more due than its total, which the payment form then asked the
        # customer to pay. The drift belongs on the counterpart side: it goes onto the
        # largest line, so the entry still balances and the receivable is exact.
        if is_multi_currency and counterpart_entries:
            target_company = round_float(sum_counterparts_record * exchange_rate, rounding=company_rounding)
            drift = round_float(target_company - sum_counterparts_company, rounding=company_rounding)
            if drift:
                key = debit_credit_key[1]
                # Never onto a tax line: booked VAT is the tax converted and rounded on its
                # own, which is the figure the tax return reports and the e-invoice states in
                # the company's currency. A tax line takes it only when there is nothing else.
                pool = [e for e in counterpart_entries if not e.get("tax")] or counterpart_entries
                largest = max(pool, key=lambda e: abs(e.get(key, 0) or 0))
                largest[key] = round_float((largest.get(key) or 0.0) + drift, rounding=company_rounding)
                sum_counterparts_company = target_company

        # Main Receivable / Payable Lines
        # Split by payment term installments if multiple term lines exist
        # The receivable/payable falls due in the terms' instalments (`PaymentTerm.schedule`,
        # in the document's currency); each instalment's company amount is its share of
        # the converted total, the last taking what is left so the entry balances exactly.
        if self.payment_terms:
            instalments = await self.payment_terms.schedule(
                sum_counterparts_record, self.date, record_rounding, exchange_rate=exchange_rate
            )
        else:
            instalments = [(self.due_date or self.date, sum_counterparts_record)]
        remaining_company = sum_counterparts_company
        for index, (inst_due_date, inst_record) in enumerate(instalments):
            if index == len(instalments) - 1:
                inst_company = remaining_company
            elif sum_counterparts_record:
                inst_company = round_float(
                    sum_counterparts_company * inst_record / sum_counterparts_record, rounding=company_rounding
                )
            else:
                inst_company = 0.0
            remaining_company = round_float(remaining_company - inst_company, rounding=company_rounding)
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": receivable_payable_account.id,
                    "contact": accounting_contact_id,
                    debit_credit_key[0]: inst_company,
                    debit_credit_key[1]: 0.0,
                    "label": self.number,
                    "currency": self.currency.id if self.currency else None,
                    "amount_currency": inst_record if debit_credit_key[0] == "debit" else -inst_record,
                    "due_date": inst_due_date,
                }
            )

        # Add counterpart entries
        lines.extend(counterpart_entries)

        # Bulk create derives its INSERT column set from the first record (plus
        # any field with a default), so an optional M2O like `tax` — present only
        # on the tax lines, not the first (receivable) line — would otherwise be
        # dropped for every row. Carry the keys on every line so the column is
        # always included.
        for line_vals in lines:
            line_vals.setdefault("tax", None)
            line_vals.setdefault("tax_base", 0.0)
            line_vals.setdefault("tax_side", None)

        # Double entry has no negative amounts. A line whose amount came out negative —
        # a down payment netted off the final invoice, a negative-quantity line — is the
        # very same posting written on the opposite column, so flip it there instead of
        # storing a negative debit/credit (which the line's own validation rejects, and
        # which would silently break every balance/aging sum that filters on a column).
        # amount_currency already carries the signed convention and needs no flip.
        for line_vals in lines:
            net = (line_vals.get("debit") or 0.0) - (line_vals.get("credit") or 0.0)
            line_vals["debit"] = net if net > 0 else 0.0
            line_vals["credit"] = -net if net < 0 else 0.0

        # Bulk insert journal entry lines
        await get_model("JournalEntryLine").create(lines)

        # Post the journal entry if balanced
        await journal_entry.post()

        # Mark document as posted
        self.state = "Posted"
        self.entry = journal_entry
        await self.save()

    async def delete(cls, records):
        """
        Only allow deleting documents that have never been posted.
        Once a document has been assigned a number (posted), it cannot be deleted.
        """
        for record in records:
            if record.number:
                raise UserError("Documents that have been posted once cannot be deleted.")
        return await super().delete(records)

    async def reset(self):
        """
        Reset the invoice to draft.
        """
        if self.state != "Cancelled":
            raise UserError("Only cancelled documents can be reset.")
        self.state = "Draft"
        await self.save()

    async def cancel(self):
        """Cancel the document, and with it its effect on the books.

        Its journal entry is cancelled, so the receivable/payable, income and tax it booked
        leave every report. (Cancelling used to change only the document's state: the entry
        stayed Posted, the cancelled invoice's revenue and receivable stayed in the ledger,
        and resetting and re-posting it booked them a second time.)

        Whatever was paid or credited against it is unmatched, not undone: a payment is money
        that really moved, so it stays posted and becomes an unapplied credit on the
        contact's account, ready to be set against another document or refunded. (A paid
        invoice's payment used to be marked Cancelled while its bank entry stayed posted —
        a payment the screens said did not exist and the books said did.)
        """
        if self.state == "Cancelled":
            raise UserError(t("This document is already cancelled."))
        await self.fetch_related("entry", "entry__lines")
        if self.entry:
            line_ids = [line.id for line in (self.entry.lines or [])]
            # Unmatching and cancelling the entry are trusted side effects of cancelling the
            # document — writes the invoicing user can't make by hand — so they are elevated.
            with elevate():
                if line_ids:
                    for reconciliation in await get_model("Reconciliation").filter(
                        Q(debit_line__in=line_ids) | Q(credit_line__in=line_ids)
                    ).all():
                        await reconciliation.unlink()
                if self.entry.state == "Posted":
                    await self.entry.cancel()

        self.state = "Cancelled"
        await self.save()

    async def register_payment(self, payment_amount, payment_date):
        """
        Register a payment against the invoice.
        """
        if self.state != "Posted":
            raise UserError("Payments can only be registered for posted invoices.")
        await get_model("Payment").create(
            {
                "invoice": self.id,
                "amount": payment_amount,
                "date": payment_date,
                "journal": self.journal.id,
                "company": self.company.id,
            }
        )
        # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
        # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
        # persists both on its own. Recomputing by hand here dates from a time when that
        # chain stopped one model short; it does not any more.

    async def action_view_entry(self):
        """Open the linked journal entry."""
        await self.fetch_related("entry")
        if not self.entry:
            raise UserError("No journal entry linked to this document.")
        return await get_action(
            model="JournalEntry",
            record_id=self.entry.id,
        )

    def tax_mentions(self) -> list:
        """The legal wording of every non-standard tax treatment the document's lines use,
        once each, in line order: `[{"tax", "treatment", "reason"}]`.

        What the printed invoice states under its lines AND what an e-invoice carries as its
        notes (BT-22) — one list, so the paper and the XML (which in Germany IS the invoice)
        state the same exemptions, the § 19 UStG small-business note among them. Reads
        `lines` and `lines__taxes`, which the caller has fetched."""
        mentions, seen = [], set()
        for line in self.lines or []:
            if line.display_type != "Product":
                continue
            for tax in line.taxes or []:
                if tax.vat_category == "Standard Rate" or tax.id in seen:
                    continue
                seen.add(tax.id)
                mentions.append({"tax": tax.name, "treatment": tax.vat_category, "reason": tax.exemption_reason or ""})
        return mentions

    async def action_add_discount(self):
        """Open Add Discount: a discount on the whole draft document, as a percentage or an
        amount, which becomes one invoice-wide discount line per set of taxes."""
        if self.state != "Draft":
            raise UserError(t("A discount can only be added to a draft document."))
        return {
            "type": "wizard",
            "model": "InvoiceDiscountWizard",
            "title": "Add Discount",
            "ctx": {"active_id": self.id, "default_document": self.id},
        }

    async def action_record_payment(self):
        """
        Open the Record Payment wizard for this document.
        """
        if self.state != "Posted":
            raise UserError("Can only record payments for posted documents.")

        if self.payment_status == "Paid":
            raise UserError("This document is already fully paid.")

        return {
            "type": "wizard",
            "model": "RecordPaymentWizard",
            "title": "Record Payment",
            "ctx": {
                "active_id": self.id,
                "default_financial_document": self.id,
            },
        }

    async def action_batch_record_payment(cls, records):
        """
        Selection action on the invoice/bill list: settle several posted documents of one
        contact with a single payment (see BatchPaymentWizard).

        Declared over the recordset, so the endpoint hands it the whole selection in one
        call — which is what "batch" meant all along.
        """
        active_ids = [document.id for document in records]

        # Validate up front so an invalid selection surfaces a toast and the wizard never
        # opens; the wizard re-validates on confirm against live state.
        await get_model("BatchPaymentWizard").analyze(active_ids)

        return {
            "type": "wizard",
            "model": "BatchPaymentWizard",
            "title": "Register Payment",
            "ctx": {
                "active_ids": active_ids,
                "active_model": "FinancialDocument",
            },
        }

    async def report_portal_qr(self):
        """The portal URL printed as a QR on the invoice, for `report.portal_url`.

        Returned by ReportAction.data_method; merged on top of the serialized record.

        It is the SAME magic link the "View Online" button in the covering email carries —
        deliberately, because a customer who kept the paper and a customer who kept the mail
        must not end up holding two independently-revocable ways in.

        None whenever there is no portal page to reach — an unpublished document type, a
        contact we cannot name, no configured base URL. The template guards on it.
        """
        # The types the portal actually publishes (see invoicing/views/portal.yaml). A
        # vendor bill goes to a supplier, who is not a portal customer, so it gets no QR.
        if self.type not in ("Customer Invoice", "Credit Note"):
            return {"portal_url": None}

        return {"portal_url": await get_model("PortalAccess").document_url("FinancialDocument", self.id)}

    async def report_invoice_data(self):
        """Everything the printed invoice states beyond its own fields — exposed to the
        template as `report.*` by the Print action's data_method.

        The portal QR (`report_portal_qr`), plus what the issuing company's invoicing regime
        requires: the heading, the seller's identifiers under their local names, the buyer's
        tax identifier label, the supply date or period, per-line HS codes, the legal wording
        of every non-standard tax treatment the lines use, the tax in the company's currency
        and the regime's legal notice. Computed here, from the same records posting checks,
        so the PDF can never claim something the books disagree with.
        """
        data = await self.report_portal_qr()
        # Whoever prints the invoice may already read it — a portal customer included — but
        # not necessarily the company, taxes and products it names. Stating those is part of
        # printing the document they hold, not a read of those records in their own right.
        with elevate():
            data.update(await self._report_regime_data())
        return data

    async def _report_regime_data(self):
        """The regime-driven half of `report_invoice_data`."""
        data = {}
        await self.fetch_related(
            "company", "company__currency", "contact", "contact__country", "invoice_address",
            "invoice_address__country", "lines", "lines__taxes", "lines__product", "lines__product__product",
        )
        regime = await self.invoice_regime()
        company = self.company
        issued = self._is_issued_document()

        # A second language the regime requires beside the document's own: every label is
        # printed in it too (`also`), from that language's translations.
        second = await self._report_second_language(regime) if issued else None
        data["second_language"] = second

        def also(text, **params):
            value = second["labels"].get(text) if second else None
            if not value:
                return None
            try:
                return value.format(**params) if params else value
            except (KeyError, IndexError, ValueError):
                return None

        # The heading.
        default_titles = {
            "Customer Invoice": "Invoice",
            "Vendor Bill": "Bill",
            "Credit Note": "Credit Note",
            "Debit Note": "Debit Note",
        }
        source_title = default_titles.get(self.type)
        title = t(source_title) if source_title else self.type
        title_second = also(source_title) if source_title else None
        regime_title = None
        if regime and self.type == "Customer Invoice" and regime.invoice_title:
            regime_title = ("invoice_title", regime.invoice_title)
        elif regime and self.type == "Credit Note" and regime.credit_note_title:
            regime_title = ("credit_note_title", regime.credit_note_title)
        if regime_title:
            field_name, source = regime_title
            title = regime.translated(field_name)
            # The record's own translation, not the catalogue: the regime's title is shipped
            # vocabulary stored per record (translate=True). Untranslated, it is no second title.
            other = regime.translated(field_name, second["code"]) if second else None
            title_second = other if other and other != source else None
        data["title"] = title
        data["title_second"] = title_second

        # The seller's identifiers, each under its local name. On every document we issue —
        # a regime only renames them and decides which are mandatory.
        seller_ids = []
        if issued and company:
            tax_id_label = (regime.tax_id_label if regime else None) or t("Tax ID")
            local_label = (regime.local_tax_id_label if regime else None) or t("Local Tax Number")
            registry_label = (regime.registry_label if regime else None) or t("Company Registry")
            if company.tax_number:
                seller_ids.append({"label": tax_id_label, "value": company.tax_number})
            if company.local_tax_number:
                seller_ids.append({"label": local_label, "value": company.local_tax_number})
            if company.company_registry:
                registry = company.company_registry
                if company.registry_authority:
                    registry = f"{company.registry_authority} {registry}"
                seller_ids.append({"label": registry_label, "value": registry})
            if company.legal_form:
                seller_ids.append({"label": t("Legal Form"), "value": company.legal_form})
            if company.share_capital is not None:
                seller_ids.append({
                    "label": t("Share Capital"),
                    "amount": company.share_capital,
                    "currency": currency_display_dict(company.currency),
                })
            if company.managing_directors:
                seller_ids.append({"label": t("Managing Directors"), "value": company.managing_directors})
        data["seller_ids"] = seller_ids

        # The buyer's tax identifier is called what THEIR country calls it.
        buyer = self.invoice_address or self.contact
        buyer_country_id = buyer.country_id if buyer else None
        buyer_regime = (await get_model("InvoiceRegime").for_countries([buyer_country_id])).get(buyer_country_id)
        data["buyer_tax_label"] = (buyer_regime and buyer_regime.tax_id_label) or t("Tax ID")

        # The supply date or period: stated whenever it differs from the invoice date, and
        # always where the regime requires it — blank then reads as the invoice date.
        supply = None
        if self.supply_end_date:
            supply = {"label": t("Supply Period"), "label_second": also("Supply Period"),
                      "start": self.supply_date, "end": self.supply_end_date}
        elif self.supply_date and self.supply_date != self.date:
            supply = {"label": t("Supply Date"), "label_second": also("Supply Date"),
                      "start": self.supply_date, "end": None}
        elif regime and regime.show_supply_date:
            supply = {"label": t("Supply Date"), "label_second": also("Supply Date"),
                      "start": self.supply_date or self.date, "end": None}
        data["supply"] = supply

        # Where the supply is made — under its tax code, or as the regime words a supply abroad.
        place = None
        if regime and regime.show_place_of_supply:
            await self.fetch_related("place_of_supply")
            state = self.place_of_supply
            buyer_country = buyer.country if buyer else None
            if buyer_country is not None and buyer_country.id != regime.country_id:
                place = regime.foreign_place_of_supply or buyer_country.name
            elif state is not None:
                place = f"{state.tax_code}-{state.name}" if state.tax_code else state.name
        data["place_of_supply"] = place

        # Per-line HS codes, keyed by line id (as text — a template key, not a number).
        hs = {"show": False, "label": t("HS Code"), "codes": {}}
        if regime and regime.hs_code_on_lines in ("Shown", "Required"):
            hs["show"] = True
            hs["label"] = regime.hs_code_label or t("HS Code")
            for line in self.lines or []:
                template = line.product.product if line.product_id else None
                if template and template.hs_code:
                    hs["codes"][str(line.id)] = template.hs_code
        data["hs"] = hs

        # The legal wording of every non-standard treatment the lines use, once each.
        mentions = self.tax_mentions()
        reverse_charge = any(mention["treatment"] == "Reverse Charge" for mention in mentions)
        data["tax_mentions"] = mentions
        data["reverse_charge"] = reverse_charge
        # Stated either way where the regime requires it — "No" is a statement too.
        states_reverse_charge = bool(
            regime and regime.show_reverse_charge and self.type in ("Customer Invoice", "Credit Note")
        )
        data["reverse_charge_statement"] = (
            (t("Yes") if reverse_charge else t("No")) if states_reverse_charge else None
        )
        data["reverse_charge_statement_second"] = (
            (also("Yes") if reverse_charge else also("No")) if states_reverse_charge else None
        )

        # The tax — and the totals, or every amount — in the company's own currency, with the
        # rate used, as much as the regime asks for.
        company_tax = None
        stated = regime.company_currency_amounts if regime else "Not Stated"
        if stated != "Not Stated" and company and company.currency:
            await self.fetch_related("currency")
            if self.currency and self.currency.id != company.currency.id:
                rate = self.exchange_rate or 1.0
                rounding = company.currency.rounding or 0.01
                tax = await self.tax_in_company_currency()
                all_amounts = stated == "Every Amount"
                company_tax = {
                    "amount": tax,
                    "currency": currency_display_dict(company.currency),
                    "currency_name": company.currency.name,
                    "rate": rate,
                    "all_amounts": all_amounts,
                    "totals": stated in ("Totals", "Every Amount"),
                }
                if all_amounts:
                    # Each line converted and rounded on its own, the subtotal their sum, and
                    # the total that subtotal plus the tax as booked — so the column adds up
                    # on the page and the tax agrees with the books and the return.
                    lines = {}
                    for line in self.lines or []:
                        if line.display_type in ("Section", "Note"):
                            continue
                        lines[str(line.id)] = {
                            "unit_price": round_float(line.unit_price * rate, rounding=rounding),
                            "subtotal": round_float(line.subtotal * rate, rounding=rounding),
                        }
                    subtotal = round_float(sum(line["subtotal"] for line in lines.values()), rounding=rounding)
                    company_tax["lines"] = lines
                else:
                    # The total before tax converted once; the total is it plus the tax as
                    # booked, so the three figures add up on the page.
                    subtotal = round_float(self.subtotal * rate, rounding=rounding)
                if company_tax["totals"]:
                    company_tax.update({
                        "subtotal": subtotal,
                        "total": round_float(subtotal + (tax or 0.0), rounding=rounding),
                    })
        data["company_currency_tax"] = company_tax

        data["credit_correction"] = (
            await self._credit_correction() if regime and regime.credit_note_states_correction else None
        )
        # What a credit or debit note corrects and why — stated wherever it is known: the law
        # asks for the original invoice's date beside its number (UK, Singapore) and for the
        # reason (Australia, UAE), and no reader is worse off for having them.
        data["original_invoice_date"] = None
        data["credit_reason"] = None
        if self.type in ("Credit Note", "Debit Note"):
            data["credit_reason"] = (self.credit_reason or "").strip() or None
            if (self.source_document or "").strip():
                original = await get_model("FinancialDocument").filter(
                    company=self.company_id, number=self.source_document.strip(), state="Posted",
                    type="Customer Invoice" if self.type == "Credit Note" else "Vendor Bill",
                ).first()
                data["original_invoice_date"] = original.date if original else None
        data["legal_notice"] = (regime.legal_notice or "") if regime else ""
        data["copy_label"] = ((regime.copy_label or "").strip() or None) if regime else None
        data["signatory"] = company.display_name if regime and regime.show_signatory and company else None
        return data

    async def _credit_correction(self):
        """What a credit note corrects, in the company's currency (UAE Executive Regulation
        Art. 60(1)(e)): the value of the supply on the invoice — as already reduced by the
        credit notes issued against it before this one — the correct value, the difference
        and the tax on it; with the reason (f). None for any other document, or when the
        invoice it names is not ours to read."""
        if self.type != "Credit Note" or not (self.source_document or "").strip():
            return None
        Document = get_model("FinancialDocument")
        invoice = await Document.filter(
            company=self.company_id, type="Customer Invoice", number=self.source_document.strip(), state="Posted"
        ).first()
        if invoice is None:
            return None
        earlier = Q(company=self.company_id, type="Credit Note", source_document=self.source_document,
                    state="Posted") & ~Q(id=self.id)
        if self.date:
            earlier &= Q(date__lte=self.date)
        credited = await Document.filter(earlier).all()
        rounding = (self.company.currency.rounding if self.company and self.company.currency else None) or 0.01

        def value(doc):
            return round_float(doc.subtotal * (doc.exchange_rate or 1.0), rounding=rounding)

        shown = round_float(value(invoice) - sum(value(doc) for doc in credited), rounding=rounding)
        difference = value(self)
        return {
            "invoice": invoice.number,
            "shown": shown,
            "correct": round_float(shown - difference, rounding=rounding),
            "difference": difference,
            "tax": round_float(self.total_tax * (self.exchange_rate or 1.0), rounding=rounding),
            "currency": currency_display_dict(self.company.currency) if self.company and self.company.currency else None,
            "reason": self.credit_reason or "",
        }

    async def _report_second_language(self, regime):
        """The language the regime requires the invoice to state its labels in beside the
        document's own: `{code, direction, labels}`, or None when it requires none or the
        document is already in it.

        Read from the language's Translation rows — the same catalogue (and the same edits)
        that translate the whole product — not the in-process cache `t()` uses, which may
        not hold that language at all and would silently answer in English.
        """
        if regime is None or not regime.second_language_id:
            return None
        await regime.fetch_related("second_language")
        language = regime.second_language
        if language is None or language.code == current_language():
            return None
        from fullfinity.engine.jinja_filters import load_translations_for_language

        labels = await load_translations_for_language(env_ctx.get(), language.id)
        return {"code": language.code, "direction": language.direction or "ltr", "labels": labels}

    async def action_send_invoice(self):
        """Open the Send Message modal with the email template pre-selected."""
        if self.state != "Posted":
            raise UserError("Can only send posted documents.")

        if self.type not in ["Customer Invoice", "Credit Note"]:
            raise UserError("Can only send Customer Invoices and Credit Notes.")

        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="financial_document_send_template").first()

        # Include the recipient directly so the frontend doesn't need to fetch. A contact
        # that is a company usually keeps no email of its own — the address belongs to the
        # person underneath it — so resolve who can actually be reached.
        await self.fetch_related("contact")
        contacts = await self.contact.send_message_contacts() if self.contact else []

        return {
            "type": "send_message",
            "model": "FinancialDocument",
            "record_id": self.id,
            "template_id": template.id if template else None,
            "contacts": contacts,
        }

    async def _link_reversal_lines(self, reversal):
        """Tie each line of `reversal` to whatever the line it reverses is tied to.

        A reversal is a copy, and a copy carries none of the links OTHER records hold to the
        original's lines — an order line's billed lines, for one. So without this, crediting
        an invoice left its order counting the goods as billed. Each app that links document
        lines answers here for its own links, reading each copy's `reversed_line` (already
        set when this runs), and passes the rest on (`super()`).
        """
        return None

    async def _pair_reversal_lines(self, reversal):
        """Record on each line of `reversal` the line of this document it reverses.

        The copy keeps the lines' order and count, so they pair up by position.
        """
        Line = get_model("FinancialDocumentLine")
        originals = await Line.filter(financial_document=self.id).order_by("sequence ASC", "id ASC").all()
        copies = await Line.filter(financial_document=reversal.id).order_by("sequence ASC", "id ASC").all()
        for original, copy in zip(originals, copies):
            await copy.update(reversed_line=original.id)

    async def action_create_reversal(self):
        """
        Create a Credit Note from a Customer Invoice or a Debit Note from a Vendor Bill.
        Uses clone() to copy all lines and taxes from the source document.
        """
        if self.state != "Posted":
            raise UserError("Can only create reversals for posted documents.")

        if self.type not in _REVERSAL_TYPE:
            raise UserError("Can only create reversals for Invoices and Bills.")

        reversal_type = _REVERSAL_TYPE[self.type]
        source_number = self.number

        # Clone the document (clones all fields with clone=True, including lines and taxes)
        reversal = await self.clone()

        today = await company_today(self.company_id)
        # Override fields for the reversal. The due date is not copied forward: dated
        # today, the reversal re-derives it from its terms (compute_due_date).
        reversal.type = reversal_type
        reversal.date = today
        # The customer's own reference stays (cloned): it is how they route the document — a
        # German authority's Leitweg-ID, a purchase order number — and a credit note sent
        # with "Reversal of …" in its place cannot be routed. What it reverses is recorded
        # in `source_document`, which the print and the e-invoice state on their own.
        reversal.source_document = source_number

        await reversal.save()
        await self._pair_reversal_lines(reversal)
        await self._link_reversal_lines(reversal)

        # Navigate to the created document using get_action helper
        action_map = {
            "Credit Note": "financial_document_credit_note_action",
            "Debit Note": "financial_document_debit_note_action",
        }
        action_identifier = action_map.get(reversal_type)

        return await get_action(
            identifier=action_identifier,
            record_id=reversal.id,
        )

    @Model.calculate("type")
    async def compute_document_side(self):
        for record in self:
            record.is_sale_document = record.type in ("Customer Invoice", "Credit Note")
            record.is_purchase_document = record.type in ("Vendor Bill", "Debit Note")

    # ==================== Payment History & Outstanding Balance ====================
    # Note: These are store=False computed fields. They are only hydrated on the primary
    # record (depth=0), not on related records, to prevent recursive computation chains.

    payment_history = JSON(
        description="Payment History",
        calculate="compute_payment_history",
        store=False,
        hint="JSON array of payments applied to this document",
    )

    outstanding_credits = JSON(
        description="Outstanding Credits",
        calculate="compute_outstanding_credits",
        store=False,
        hint="JSON array of available credits from this contact",
    )

    outstanding_debits = JSON(
        description="Outstanding Debits",
        calculate="compute_outstanding_debits",
        store=False,
        hint="JSON array of unpaid invoices from this contact",
    )

    tax_breakdown = JSON(
        description="Tax Breakdown",
        calculate="compute_tax_breakdown",
        store=False,
        hint="JSON array of taxes grouped by tax name",
    )
    # Whether any line carries import VAT levied on the customs value — what puts the
    # Customs Value column on a bill. Only bills from abroad need it, so it is not shown on
    # every bill.
    levies_customs_value = Boolean(
        description="Levies Import VAT on the Customs Value",
        calculate="compute_levies_customs_value",
        store=False,
    )

    related_documents_count = Integer(
        description="Related Documents Count",
        calculate="compute_related_documents_count",
        store=False,
    )

    @Model.calculate()
    async def compute_related_documents_count(self):
        """Count of related credit/debit notes for this invoice/bill."""
        for record in self:
            if not record.number:
                record.related_documents_count = 0
                continue

            env = env_ctx.get()
            FinancialDocument = get_model("FinancialDocument")

            if record.type in ["Customer Invoice", "Vendor Bill"]:
                # Scoped to this document's own company. `number` is not unique — each
                # company's journal numbers from its own sequence, so every company holds
                # an INV-…-00001 — and a user with more than one company ticked sees them
                # all. Matching on the string alone counted another company's credit notes
                # against this invoice.
                count = await FinancialDocument.filter(
                    source_document=record.number, company=record.company_id
                ).count()
                record.related_documents_count = count
            else:
                record.related_documents_count = 0

    async def action_view_related_documents(self):
        """Navigate to view related credit/debit notes."""
        if not self.number:
            raise UserError("Document must be saved first.")

        # Determine the action based on document type
        if self.type == "Customer Invoice":
            action_identifier = "financial_document_credit_note_action"
        elif self.type == "Vendor Bill":
            action_identifier = "financial_document_debit_note_action"
        else:
            raise UserError("No related documents for this document type.")

        return await get_action(
            identifier=action_identifier,
            # Company-scoped for the same reason the count above is: the number alone
            # names a document in every company that has one.
            global_filter=f"Q(source_document__eq='{self.number}') & Q(company__id__eq={self.company_id})",
        )

    async def open_form_action(self):
        """The window that opens this document: its type's own menu action, on this record."""
        return await get_action(identifier=_document_action(self.type), record_id=self.id)

    async def action_view_source_document(self):
        """Navigate to view the source invoice/bill."""
        if not self.source_document:
            raise UserError("No source invoice or bill linked.")

        env = env_ctx.get()
        FinancialDocument = get_model("FinancialDocument")
        # `.first()` on a number that is not unique across companies would open whichever
        # row came back — another company's invoice, to a user with both ticked.
        source = await FinancialDocument.filter(
            number=self.source_document, company=self.company_id
        ).first()

        if not source:
            raise UserError(t("Source {source_document} not found.", source_document=self.source_document))

        # Determine action based on source type
        action_map = {
            "Customer Invoice": "financial_document_customer_invoice_action",
            "Vendor Bill": "financial_document_vendor_bill_action",
        }
        action_identifier = action_map.get(source.type)

        if not action_identifier:
            raise UserError("Unknown source type.")

        return await get_action(
            identifier=action_identifier,
            record_id=source.id,
        )

    @Model.calculate("lines", "lines__taxes", "lines__subtotal", "lines__total", "lines__display_type", "tax_rule")
    async def compute_tax_breakdown(self):
        """Compute the document's tax breakdown for the form, portal and PDF.

        Delegates to Tax.compute_breakdown so split taxes (e.g. India
        CGST/SGST) render as separate component lines while single-account
        taxes collapse to one line under the tax name.
        Returns JSON array: [{name, amount, currency}].
        """
        await self.fetch_related("currency")

        Tax = get_model("Tax")

        for record in self:
            # Resolve currency on the record itself: the recordset-level fetch above can leave
            # it unhydrated on individual records under the compute's zeroed hydration depth,
            # and compute_breakdown reads currency.symbol — an unfetched relation there raised
            # (and, before this was surfaced, silently produced no breakdown).
            await record.fetch_related("currency")
            # The same taxes and the same net the totals and the posting use: the line's
            # stored (already mapped) taxes, the line discount included (quantity × unit
            # price ignored the discount, so the printed breakdown disagreed with the
            # document's own total).
            line_inputs = [
                (list(line.taxes or []), line.subtotal, line.total - line.subtotal)
                for line in (record.lines or [])
                if line.display_type == "Product" and line.taxes
            ]
            record.tax_breakdown = await Tax.compute_breakdown(line_inputs, currency=record.currency)

    @Model.calculate("lines", "lines__taxes", "lines__taxes__levied_on_customs_value", "lines__customs_value")
    async def compute_levies_customs_value(self):
        """A line with import VAT levied on the customs value, or one already given a
        Customs Value (so a figure entered is never hidden once its tax is taken off)."""
        for record in self:
            record.levies_customs_value = any(
                line.customs_value is not None
                or any(tax.levied_on_customs_value for tax in (line.taxes or []))
                for line in (record.lines or [])
                if line.display_type == "Product"
            )

    @Model.calculate("entry", "entry__lines", "entry__lines__amount_residual")
    async def compute_payment_history(self):
        """What settled this document, as rows for the LinkedRecords widget.

        Traces document JEL -> Reconciliation -> opposite JEL -> JournalEntry -> Payment (or
        the counterpart document, or a hand-matched entry).

        Batched across the page: the five queries below are issued ONCE for every document in
        hand, then each document picks its own rows out of the shared maps. It used to be
        four queries per record, and every non-stored calculated field is hydrated on an
        unscoped read, so a plain `FinancialDocument.filter(...).all()` paid all four per row.
        """
        records = [record for record in self]
        for record in records:
            record.payment_history = []

        await self.fetch_related("entry__lines__account", "currency")

        # Each document's own receivable/payable lines — the anchor its history hangs off.
        lines_by_record = {}
        for record in records:
            if not record.entry:
                continue
            # The recordset-level deep fetch above can leave the nested account partial under
            # the compute's zeroed hydration depth, so fetch it before reading
            # `line.account.type` (else a silently-empty history — the bug this guards).
            await record.entry.fetch_related("lines", "lines__account")
            anchor_ids = {
                line.id
                for line in (record.entry.lines or [])
                if line.account and line.account.type in ("Receivable", "Payable")
            }
            if anchor_ids:
                lines_by_record[record.id] = anchor_ids

        all_anchor_ids = set().union(*lines_by_record.values()) if lines_by_record else set()
        if not all_anchor_ids:
            return

        Reconciliation = get_model("Reconciliation")
        recons = (
            await Reconciliation.filter(
                Q(debit_line__in=list(all_anchor_ids)) | Q(credit_line__in=list(all_anchor_ids))
            )
            .prefetch_related("debit_line", "credit_line", "currency")
            .all()
        )
        if not recons:
            return

        opposite_ids = set()
        for recon in recons:
            opposite_ids.add(recon.debit_line.id)
            opposite_ids.add(recon.credit_line.id)
        opposite_ids -= all_anchor_ids

        JEL = get_model("JournalEntryLine")
        opposite_lines = (
            await JEL.filter(id__in=list(opposite_ids)).prefetch_related("entry").all()
            if opposite_ids
            else []
        )
        opp_line_map = {line.id: line for line in opposite_lines}
        entry_ids = [line.entry.id for line in opposite_lines if line.entry]

        Payment = get_model("Payment")
        payments = (
            await Payment.filter(entry__in=entry_ids).prefetch_related("journal").all()
            if entry_ids
            else []
        )
        payment_by_entry = {p.entry.id: p for p in payments}

        # A match whose other side is not a payment still points at something the user can
        # open — the credit note that was applied, or an entry someone matched by hand.
        FinancialDocument = get_model("FinancialDocument")
        counterpart_docs = (
            await FinancialDocument.filter(entry__in=entry_ids).all() if entry_ids else []
        )
        doc_by_entry = {d.entry_id: d for d in counterpart_docs}

        for record in records:
            anchor_ids = lines_by_record.get(record.id)
            if not anchor_ids:
                continue

            history = []
            for recon in recons:
                debit_id = recon.debit_line.id
                credit_id = recon.credit_line.id
                # Only reconciliations touching THIS document's lines.
                if debit_id not in anchor_ids and credit_id not in anchor_ids:
                    continue
                opposite_id = credit_id if debit_id in anchor_ids else debit_id
                opp_line = opp_line_map.get(opposite_id)
                if not opp_line or not opp_line.entry:
                    continue

                entry_id = opp_line.entry.id
                payment = payment_by_entry.get(entry_id)
                display_currency = recon.currency or record.currency

                if payment:
                    history.append(
                        {
                            "id": recon.id,
                            "payment_id": payment.id,
                            "model": "Payment",
                            "record_id": payment.id,
                            "record_type": "Payment",
                            "date": payment.date.isoformat() if payment.date else None,
                            "number": payment.number or "",
                            "journal": payment.journal.display_name if payment.journal else "",
                            "amount": float(recon.amount),
                            "state": payment.state,
                            "currency": currency_display_dict(display_currency),
                        }
                    )
                    continue

                counterpart = doc_by_entry.get(entry_id)
                if counterpart:
                    history.append(
                        {
                            "id": recon.id,
                            "payment_id": None,
                            "model": "FinancialDocument",
                            "record_id": counterpart.id,
                            "record_type": counterpart.type,
                            "date": recon.date.isoformat() if recon.date else None,
                            "number": counterpart.number or opp_line.label or "",
                            "journal": "",
                            "amount": float(recon.amount),
                            "state": "Matched",
                            "currency": currency_display_dict(display_currency),
                        }
                    )
                    continue

                history.append(
                    {
                        "id": recon.id,
                        "payment_id": None,
                        "model": "JournalEntry",
                        "record_id": entry_id,
                        "record_type": "Journal Entry",
                        "date": recon.date.isoformat() if recon.date else None,
                        # The entry's REFERENCE names what raised it (the document number,
                        # or "Payment PAY-00003"); its own number identifies the ledger row,
                        # which is not what a payment history is asking about.
                        "number": (
                            opp_line.entry.reference
                            or opp_line.entry.number
                            or opp_line.label
                            or "Journal Entry"
                        ),
                        "journal": "",
                        "amount": float(recon.amount),
                        "state": "Matched",
                        "currency": currency_display_dict(display_currency),
                    }
                )

            history.sort(key=lambda row: row["date"] or "", reverse=True)
            record.payment_history = history

    # What settles each kind of document: the direction money moves AND who it moves with.
    # The partner decides the control account (Customer → Receivable, Vendor → Payable), the
    # direction decides the side — so a credit note is settled by money SENT to a CUSTOMER,
    # and a debit note by money RECEIVED from a VENDOR. One table, read by every door that
    # pays a document (the payment wizard, online payment, outstanding credits).
    _SETTLING_PAYMENT_SIDE = {
        "Customer Invoice": ("Receive", "Customer"),
        "Credit Note": ("Send", "Customer"),
        "Vendor Bill": ("Send", "Vendor"),
        "Debit Note": ("Receive", "Vendor"),
    }

    def settling_payment_side(self):
        """`(payment type, partner type)` of the payment that settles this document."""
        return self._SETTLING_PAYMENT_SIDE[self.type]

    @Model.calculate("contact", "state", "type")
    async def compute_outstanding_credits(self):
        """Credits this contact has available, as rows for the LinkedRecords widget.

        For a Customer Invoice / Debit Note those are Credit Notes; for a Vendor Bill /
        Credit Note, Debit Notes (applied through a bridging entry, so they may sit on the
        other control account). Payments are only those that can settle THIS document on
        its own account: the unallocated payments of `settling_payment_side` — customer
        receipts for an invoice, customer refunds for a credit note, vendor payments for a
        bill, vendor refunds for a debit note. Offering a customer receipt to a vendor's
        debit note proposed a match across Receivable and Payable that could never clear.

        Batched across the page. This used to run two queries per record — one of them with
        a four-level prefetch over every posted payment of the contact — and every non-stored
        calculated field is hydrated on an unscoped read, so a plain
        `FinancialDocument.filter(...).all()` paid that per row. The documents on a page
        share very few (contact, company) pairs and only two contexts, so the same rows are
        fetched once and bucketed here.
        """
        records = [record for record in self]
        for record in records:
            record.outstanding_credits = []

        CUSTOMER = ("Customer Invoice", "Debit Note")
        VENDOR = ("Vendor Bill", "Credit Note")
        CONTEXTS = {"customer": ["Credit Note"], "vendor": ["Debit Note"]}

        await self.fetch_related("currency", "company")
        wanted = {}
        for record in records:
            if not record.contact or record.state != "Posted" or not record.company:
                continue
            if record.type in CUSTOMER:
                context = "customer"
            elif record.type in VENDOR:
                context = "vendor"
            else:
                continue
            wanted[record.id] = (context, record.contact.id, record.company.id)
        if not wanted:
            return
        # The payment side each record needs, keyed separately from the document context:
        # a Customer Invoice and a Debit Note share a credit-document context but are
        # settled by payments on different ledgers.
        payment_side = {
            record.id: record.settling_payment_side() for record in records if record.id in wanted
        }

        FinancialDocument = get_model("FinancialDocument")
        Payment = get_model("Payment")

        docs_by_key, payments_by_key = {}, {}
        for context in {ctx for ctx, _c, _co in wanted.values()}:
            credit_types = CONTEXTS[context]
            contacts = {c for ctx, c, _co in wanted.values() if ctx == context}
            companies = {co for ctx, _c, co in wanted.values() if ctx == context}

            for doc in (
                await FinancialDocument.filter(
                    contact__in=list(contacts),
                    company__in=list(companies),
                    type__in=credit_types,
                    state="Posted",
                    payment_status__in=["Unpaid", "Partially Paid"],
                )
                .prefetch_related("currency")
                .all()
            ):
                docs_by_key.setdefault((context, doc.contact_id, doc.company_id), []).append(doc)

        for side in set(payment_side.values()):
            payment_type, partner_type = side
            ids = [rid for rid, s in payment_side.items() if s == side]
            contacts = {wanted[rid][1] for rid in ids}
            companies = {wanted[rid][2] for rid in ids}
            for payment in (
                await Payment.filter(
                    contact__in=list(contacts),
                    company__in=list(companies),
                    type=payment_type,
                    partner_type=partner_type,
                    state="Posted",
                )
                .prefetch_related("entry", "entry__lines", "entry__lines__account", "currency")
                .all()
            ):
                payments_by_key.setdefault(
                    (side, payment.contact_id, payment.company_id), []
                ).append(payment)

        for record in records:
            key_parts = wanted.get(record.id)
            if not key_parts:
                continue
            key = key_parts
            result = []

            for doc in docs_by_key.get(key, []):
                if doc.id == record.id:
                    continue  # Skip self
                available = float(doc.total_due)
                if available > 0:
                    result.append(
                        {
                            "id": doc.id,
                            "date": doc.date.isoformat() if doc.date else None,
                            "number": doc.number,
                            "total_amount": float(doc.total_amount),
                            "available": available,
                            "record_type": doc.type,
                            "model": "FinancialDocument",
                            "currency": currency_display_dict(doc.currency),
                        }
                    )

            payment_key = (payment_side[record.id], key[1], key[2])
            for payment in payments_by_key.get(payment_key, []):
                # Unallocated funds are what is left on the payment's receivable/payable line.
                unallocated = 0
                if payment.entry:
                    for line in payment.entry.lines or []:
                        if line.account and line.account.type in ("Receivable", "Payable"):
                            unallocated += abs(line.amount_residual)
                if unallocated > 0.001:
                    result.append(
                        {
                            "id": payment.id,
                            "date": payment.date.isoformat() if payment.date else None,
                            "number": payment.number or f"Payment #{payment.id}",
                            "total_amount": float(payment.total_amount),
                            "available": unallocated,
                            "record_type": "Payment",
                            "model": "Payment",
                            "currency": currency_display_dict(payment.currency),
                        }
                    )

            # Oldest first — FIFO application order.
            result.sort(key=lambda row: row["date"] or "")
            record.outstanding_credits = result

    @Model.calculate("contact", "state", "type")
    async def compute_outstanding_debits(self):
        """Documents this credit/debit note can be offset against.

        A Credit Note offsets Customer Invoices and Debit Notes; a Debit Note offsets Vendor
        Bills and Credit Notes. Batched across the page for the same reason as
        `compute_outstanding_credits` — this ran a prefetching query per record, on every
        unscoped read of the model.
        """
        records = [record for record in self]
        for record in records:
            record.outstanding_debits = []

        DEBIT_TYPES = {
            "Credit Note": ["Customer Invoice", "Debit Note"],
            "Debit Note": ["Vendor Bill", "Credit Note"],
        }

        await self.fetch_related("currency", "company")
        wanted = {}
        for record in records:
            if not record.contact or record.state != "Posted" or not record.company:
                continue
            if record.type not in DEBIT_TYPES:
                continue
            wanted[record.id] = (record.type, record.contact.id, record.company.id)
        if not wanted:
            return

        FinancialDocument = get_model("FinancialDocument")
        docs_by_key = {}
        for doc_type in {t for t, _c, _co in wanted.values()}:
            contacts = {c for t, c, _co in wanted.values() if t == doc_type}
            companies = {co for t, _c, co in wanted.values() if t == doc_type}
            for doc in (
                await FinancialDocument.filter(
                    contact__in=list(contacts),
                    company__in=list(companies),
                    type__in=DEBIT_TYPES[doc_type],
                    state="Posted",
                    payment_status__in=["Unpaid", "Partially Paid"],
                )
                .prefetch_related("currency")
                .all()
            ):
                docs_by_key.setdefault((doc_type, doc.contact_id, doc.company_id), []).append(doc)

        for record in records:
            key = wanted.get(record.id)
            if not key:
                continue
            result = []
            for doc in docs_by_key.get(key, []):
                if doc.id == record.id:
                    continue  # Skip self
                amount_due = float(doc.total_due)
                if amount_due > 0:
                    result.append(
                        {
                            "id": doc.id,
                            "date": doc.date.isoformat() if doc.date else None,
                            "number": doc.number,
                            "total_amount": float(doc.total_amount),
                            "amount_due": amount_due,
                            "record_type": doc.type,
                            "model": "FinancialDocument",
                            "currency": currency_display_dict(doc.currency),
                        }
                    )
            # Oldest first.
            result.sort(key=lambda row: row["date"] or "")
            record.outstanding_debits = result

    async def action_view_allocation(self, item_id=None, item=None, **kwargs):
        """
        Open whatever a payment-history row was matched against.

        A row is a payment more often than not, but a match can just as well be another
        document (a credit note applied here) or a journal entry someone matched by hand.
        The row carries which one it is; when it doesn't, the reconciliation is traced.
        """
        model = item.get("model") if item else None
        record_id = (item.get("record_id") or item.get("payment_id")) if item else None
        record_type = item.get("record_type") if item else None

        if not model or not record_id:
            model, record_id, record_type = await self._trace_allocation(item_id)

        if model == "Payment":
            return await get_action(model="Payment", record_id=record_id)

        if model == "JournalEntry":
            return await get_action(identifier="journal_entry_action", record_id=record_id)

        return await get_action(identifier=_document_action(record_type), record_id=record_id)

    async def _trace_allocation(self, item_id):
        """Resolve a reconciliation to the record on its other side.

        Returns (model, record_id, record_type). The row normally carries this already —
        this is the path for a row rendered before the metadata existed.
        """
        if not item_id:
            raise UserError("No allocation specified.")

        Reconciliation = get_model("Reconciliation")
        recon = (
            await Reconciliation.filter(id=item_id)
            .prefetch_related("debit_line", "credit_line", "debit_line__entry", "credit_line__entry")
            .first()
        )
        if not recon:
            raise UserError("Reconciliation not found.")

        await self.fetch_related("entry")
        own_entry_id = self.entry.id if self.entry else None
        entry_ids = []
        for jel in [recon.debit_line, recon.credit_line]:
            if jel and jel.entry and jel.entry.id != own_entry_id:
                entry_ids.append(jel.entry.id)

        if not entry_ids:
            raise UserError("This allocation has nothing to open.")

        Payment = get_model("Payment")
        payment = await Payment.filter(entry__in=entry_ids).first()
        if payment:
            return "Payment", payment.id, "Payment"

        FinancialDocument = get_model("FinancialDocument")
        document = await FinancialDocument.filter(entry__in=entry_ids).first()
        if document:
            return "FinancialDocument", document.id, document.type

        return "JournalEntry", entry_ids[0], "Journal Entry"

    async def action_unreconcile(self, item_id=None, **kwargs):
        """
        Remove a payment allocation (unreconcile).
        item_id is the reconciliation ID.
        """
        if not item_id:
            raise UserError("No reconciliation specified.")

        # The caller must be allowed to change THIS document; what un-reconciling then does to
        # the books (invoicing_user holds no Reconciliation access) is the system's to do.
        await type(self).validate_access([self], "update", env_ctx.get())

        Reconciliation = get_model("Reconciliation")
        with as_company(self.company_id), elevate():
            await self.fetch_related("entry__lines")
            own_lines = {line.id for line in (self.entry.lines if self.entry else []) or []}
            recon = await Reconciliation.filter(id=item_id).first()
            # Only an allocation of this document — the id arrives from the client, and an
            # elevated unlink must not take any reconciliation it is handed.
            if not recon or not {recon.debit_line_id, recon.credit_line_id} & own_lines:
                raise UserError("Reconciliation not found.")
            await recon.unlink()
        # The reconcile above is enough: `compute_totals` declares `entry__lines__amount_residual`
        # and `compute_payment_status` declares `total_due`, so the cascade recomputes and
        # persists both on its own. Recomputing by hand here dates from a time when that
        # chain stopped one model short; it does not any more.

        return {"type": "notify", "color": "green", "message": "Payment allocation removed."}

    async def action_view_credit(self, item_id=None, item=None, **kwargs):
        """
        Navigate to view a credit (Credit Note/Debit Note or Payment) from outstanding credits.
        """
        if not item_id:
            raise UserError("No record specified.")

        # Check if it's a Payment or FinancialDocument based on item metadata
        model = item.get("model") if item else None

        if model == "Payment":
            return await get_action(
                model="Payment",
                record_id=item_id,
            )

        record_type = (item.get("record_type") if item else None) or "Credit Note"
        return await get_action(identifier=_document_action(record_type), record_id=item_id)

    async def action_view_debit(self, item_id=None, item=None, **kwargs):
        """
        Navigate to view an invoice/bill from outstanding debits.
        """
        if not item_id:
            raise UserError("No document specified.")

        # Use item metadata if available to avoid extra query
        record_type = item.get("record_type") if item else None

        if not record_type:
            # Fallback: fetch from database
            FinancialDocument = get_model("FinancialDocument")
            doc = await FinancialDocument.filter(id=item_id).first()
            if not doc:
                raise UserError("Document not found.")
            record_type = doc.type

        return await get_action(identifier=_document_action(record_type), record_id=item_id)

    async def action_apply_credit(self, item_id=None, item=None, **kwargs):
        """
        Open wizard to apply a specific credit (Credit Note/Debit Note or Payment) to this document.
        """
        if not item_id:
            raise UserError("No credit specified.")

        if self.state != "Posted":
            raise UserError("Can only apply credits to posted documents.")

        if self.payment_status == "Paid":
            raise UserError("This document is already fully paid.")

        # Check if it's a Payment or FinancialDocument based on item metadata
        model = item.get("model") if item else "FinancialDocument"

        if model == "Payment":
            return {
                "type": "wizard",
                "model": "ApplyCreditWizard",
                "title": "Apply Payment",
                "ctx": {
                    "active_id": self.id,
                    "default_target_document": self.id,
                    "default_payment": item_id,
                },
            }
        else:
            return {
                "type": "wizard",
                "model": "ApplyCreditWizard",
                "title": "Apply Credit",
                "ctx": {
                    "active_id": self.id,
                    "default_target_document": self.id,
                    "default_credit_document": item_id,
                },
            }

    async def action_apply_debit(self, item_id=None, item=None, **kwargs):
        """
        Open wizard to apply this Credit Note/Debit Note to a specific Invoice/Bill.
        Called from outstanding_debits LinkedRecords widget.
        """
        if not item_id:
            raise UserError("No document specified.")

        if self.state != "Posted":
            raise UserError("Can only apply credits from posted documents.")

        if self.payment_status == "Paid":
            raise UserError("This credit has already been fully applied.")

        # self is the Credit Note/Debit Note, item_id is the Invoice/Bill to apply to
        return {
            "type": "wizard",
            "model": "ApplyCreditWizard",
            "title": "Apply Credit to Invoice",
            "ctx": {
                "active_id": item_id,
                "default_target_document": item_id,
                "default_credit_document": self.id,
            },
        }
