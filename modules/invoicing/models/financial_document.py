from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float
from datetime import date as _date, date, timedelta
from collections import defaultdict


class FinancialDocument(Model):
    _verbose_name = "Financial Document"
    _name_field = "number"
    _collaborate = True
    _track = True
    _collaborate_contact = ["contact"]

    # Restrict field editing when document is Posted or Cancelled
    # Only these fields can be modified in those states
    # Note: Computed fields are automatically allowed via elevate() in compute methods
    _controlled_edits = {
        "exclusions": ["terms_conditions", "state"],
        "condition": "Q(state__in=['Posted', 'Cancelled'])",
    }

    number = Char(
        max_length=50,
        description="Number",
        required=True,
        default="Draft",
        clone=False,
    )
    date = Date(description="Date", required=True, default=_date.today())
    due_date = Date(
        description="Due Date",
        required=True,
        default=_date.today(),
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
        store=True,
        clone=False,
    )
    contact = ManyToOne(
        "Contact",
        related_name="financial_documents",
        required=True,
        description="Contact",
        on_delete="RESTRICT",
    )
    different_address = Boolean(
        description="Use Different Addresses",
        default=False,
        hint="Enable to set separate invoice and delivery addresses",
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
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="financial_documents",
        description="Payment Terms",
        on_delete="SET NULL",
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="financial_documents",
        description="Tax Rule",
        hint="Apply specific tax rules based on customer location",
        on_delete="SET NULL",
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
    )

    journal = ManyToOne(
        "Journal",
        related_name="financial_documents",
        required=True,
        description="Journal",
        on_delete="RESTRICT",
    )
    type = Selection(
        choices=["Customer Invoice", "Vendor Bill", "Credit Note", "Debit Note"],
        description="Type",
        required=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="financial_documents",
        description="Currency",
        default=lambda self: self.get_default_currency(),
        on_delete="RESTRICT",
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
    )
    subtotal = Monetary(description="Subtotal", calculate="compute_totals", store=True, currency_field="currency")

    total_amount = Monetary(
        description="Total Amount", calculate="compute_totals", store=True, currency_field="currency"
    )
    total_tax = Monetary(description="Total Tax", calculate="compute_totals", store=True, currency_field="currency")
    total_due = Monetary(description="Total Due", calculate="compute_totals", store=True, currency_field="currency")
    amount_paid = Monetary(description="Amount Paid", calculate="compute_totals", store=True, currency_field="currency")
    payment_lines = OneToMany(
        "Payment",
        related_name="financial_document",
        description="Payments Applied",
        clone=False,
    )
    reference = Char(
        max_length=255,
        description="Reference",
    )
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Terms and conditions displayed on printed document",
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
    recurring_invoice = ManyToOne(
        "RecurringInvoice",
        related_name="generated_invoices",
        description="Recurring Invoice",
        hint="The recurring schedule that generated this document.",
        on_delete="SET NULL",
        clone=False,
    )
    source_document = Char(
        max_length=50,
        description="Source Document",
        hint="The original document number this credit/debit note reverses",
        clone=False,
    )

    async def get_default_currency(self):
        """
        Get the default currency for the document.
        Uses company currency as default (not journal currency).
        """
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.ui_effect("type")
    async def on_type_change(self):
        """
        When document type changes, auto-select the appropriate journal.
        """
        if self.type:
            journal = await self.get_journal_by_type()
            if journal:
                self.journal = journal

    @Model.ui_effect("company")
    async def on_company_change(self):
        """
        When company changes, update currency, journal, and terms & conditions.
        """
        if self.company:
            await self.fetch_related("company", "company__currency")
            if self.company.currency:
                self.currency = self.company.currency
            # Also update journal to match new company
            if self.type:
                journal = await self.get_journal_by_type()
                if journal:
                    self.journal = journal
            # Update terms & conditions from new company's default
            CompanyConfig = get_model("CompanyConfig")
            company_id = self.company.id
            default_tc = await CompanyConfig.get_value("default_terms_conditions", company_id)
            if default_tc:
                self.terms_conditions = default_tc
        else:
            self.terms_conditions = None

    @Model.ui_effect("contact")
    async def on_contact_change(self):
        """
        When contact changes, set payment_terms and tax_rule from contact.
        For payment terms, uses parent company's terms if contact has a parent.
        Also computes due date based on payment terms.
        """
        if self.contact:
            await self.fetch_related("contact", "contact__parent", "company")

            # Resolve the tax rule: the contact's explicit
            # rule if set, otherwise the best auto-apply rule for their country.
            TaxRule = get_model("TaxRule")
            self.tax_rule = await TaxRule.get_tax_rule(self.contact, self.company)

            # Set payment terms based on document type
            payment_terms = None
            if self.type in ["Customer Invoice", "Credit Note"]:
                payment_terms = await self.contact.get_customer_payment_terms()
                if payment_terms:
                    self.payment_terms = payment_terms
            elif self.type in ["Vendor Bill", "Debit Note"]:
                payment_terms = await self.contact.get_vendor_payment_terms()
                if payment_terms:
                    self.payment_terms = payment_terms

            # Compute due date from payment terms (since ui_effect won't chain)
            if payment_terms and self.date:
                await payment_terms.fetch_related("lines")
                if payment_terms.lines:
                    sorted_lines = sorted(payment_terms.lines, key=lambda x: x.days or 0)
                    if sorted_lines:
                        last_line = sorted_lines[-1]
                        if last_line.days is not None:
                            from datetime import timedelta

                            self.due_date = self.date + timedelta(days=last_line.days)

            # Set default addresses
            env = env_ctx.get()
            Contact = get_model("Contact")
            lookup_contact = self.contact.parent if self.contact.parent else self.contact
            addresses = await Contact.filter(parent=lookup_contact).all()

            has_invoice_addr = any(a.type == "Invoice Address" for a in addresses)
            has_delivery_addr = any(a.type == "Delivery Address" for a in addresses)

            if has_invoice_addr or has_delivery_addr:
                self.different_address = True
                await self._set_default_addresses()
            else:
                self.different_address = False
                self.invoice_address = self.contact
                self.delivery_address = self.contact

    @Model.ui_effect("different_address")
    async def on_different_address_change(self):
        """Toggle address fields based on the different address switch."""
        if not self.contact:
            return

        if self.different_address:
            await self._set_default_addresses()
        else:
            self.invoice_address = self.contact
            self.delivery_address = self.contact

    async def _set_default_addresses(self):
        """Set default invoice and delivery addresses from contact's related company."""
        if not self.contact:
            return

        env = env_ctx.get()
        Contact = get_model("Contact")

        await self.fetch_related("contact__parent")
        lookup_contact = self.contact.parent if self.contact.parent else self.contact

        addresses = await Contact.filter(parent=lookup_contact).all()

        invoice_addr = None
        delivery_addr = None

        for addr in addresses:
            if addr.type == "Invoice Address" and not invoice_addr:
                invoice_addr = addr
            elif addr.type == "Delivery Address" and not delivery_addr:
                delivery_addr = addr

        self.invoice_address = invoice_addr or self.contact
        self.delivery_address = delivery_addr or self.contact

    @Model.ui_effect("payment_terms", "date")
    async def on_payment_terms_change(self):
        """
        When payment terms or date changes, compute due date from payment terms.
        """
        if self.payment_terms and self.date:
            await self.fetch_related("payment_terms", "payment_terms__lines")
            if self.payment_terms.lines:
                # Get the last line (final payment due date)
                sorted_lines = sorted(self.payment_terms.lines, key=lambda x: x.days or 0)
                if sorted_lines:
                    last_line = sorted_lines[-1]
                    if last_line.days is not None:
                        from datetime import timedelta

                        self.due_date = self.date + timedelta(days=last_line.days)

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
                self.exchange_rate = await CurrencyRate.get_rate(self.currency.id, self.company.id, self.date)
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
                await record.fetch_related("company", "company__currency")
                company_rounding = 0.01  # Default
                if record.company and record.company.currency and record.company.currency.rounding:
                    company_rounding = record.company.currency.rounding

                # Use same rounding as post_document() for consistency
                record.amount_company_currency = round_float(
                    record.total_amount * record.exchange_rate, rounding=company_rounding
                )
            else:
                record.amount_company_currency = record.total_amount or 0.0

    async def get_display_name(self):
        self.display_name = self.number

    async def name_search(cls, term=None, limit=None, filters=None, operator="icontains"):
        if term:
            search_q = Q(number__icontains=term)
            filters = (filters & search_q) if filters else search_q
            return await super().name_search(limit=limit, filters=filters)
        return await super().name_search(term=term, limit=limit, filters=filters)

    async def _default_get(cls, context=None):
        """
        Override to set defaults based on document type and configuration.
        """
        defaults = await super()._default_get(context)

        env = env_ctx.get()
        companies = env.active_company_ids
        company_id = companies[0] if companies else None

        # Get document type from context (set by action)
        record_type = None
        if context:
            record_type = context.get("default_type")

        if record_type and company_id:
            CompanyConfig = get_model("CompanyConfig")
            Journal = get_model("Journal")

            # Set default journal based on document type and company
            if not defaults.get("journal"):
                journal = None
                if record_type in ["Customer Invoice", "Credit Note"]:
                    # Try company-specific journal first, fall back to any Sale journal
                    journal = await Journal.filter(type="Sale", company__id__eq=company_id).first()
                    if not journal:
                        journal = await Journal.filter(type="Sale").first()
                elif record_type in ["Vendor Bill", "Debit Note"]:
                    # Try company-specific journal first, fall back to any Purchase journal
                    journal = await Journal.filter(type="Purchase", company__id__eq=company_id).first()
                    if not journal:
                        journal = await Journal.filter(type="Purchase").first()
                if journal:
                    defaults["journal"] = journal.id

            # Set default payment terms based on document type
            if record_type in ["Customer Invoice", "Credit Note"]:
                default_terms = await CompanyConfig.get_value("default_customer_payment_terms", company_id)
                if default_terms and not defaults.get("payment_terms"):
                    defaults["payment_terms"] = default_terms
            elif record_type in ["Vendor Bill", "Debit Note"]:
                default_terms = await CompanyConfig.get_value("default_vendor_payment_terms", company_id)
                if default_terms and not defaults.get("payment_terms"):
                    defaults["payment_terms"] = default_terms

            # Set default terms and conditions from company settings
            default_tc = await CompanyConfig.get_value("default_terms_conditions", company_id)
            if default_tc and not defaults.get("terms_conditions"):
                defaults["terms_conditions"] = default_tc

        return defaults

    async def get_journal_by_type(self):
        # Get company ID - either from self.company or from user's default company
        company_id = None
        if self.company:
            company_id = self.company.id
        if not company_id:
            company = await get_user_company(self)
            company_id = company.id if company else None

        if self.type:
            Journal = get_model("Journal")
            journal = None
            if self.type in ["Customer Invoice", "Credit Note"]:
                # Try company-specific journal first, fall back to any Sale journal
                if company_id:
                    journal = await Journal.filter(type="Sale", company__id__eq=company_id).first()
                if not journal:
                    journal = await Journal.filter(type="Sale").first()
            elif self.type in ["Vendor Bill", "Debit Note"]:
                # Try company-specific journal first, fall back to any Purchase journal
                if company_id:
                    journal = await Journal.filter(type="Purchase", company__id__eq=company_id).first()
                if not journal:
                    journal = await Journal.filter(type="Purchase").first()
            return journal

    async def _tax_rule_mapped_taxes(self, taxes):
        """Apply this document's tax rule to a list of taxes.

        Returns the mapped taxes when a tax rule is set (e.g. swap domestic VAT
        for an export/reverse-charge tax, or drop a tax entirely), otherwise the
        taxes unchanged. Non-destructive: the line's stored taxes are the source.
        """
        taxes = list(taxes or [])
        if not taxes:
            return taxes
        await self.fetch_related("tax_rule")
        if not self.tax_rule:
            return taxes
        return await self.tax_rule.map_tax(taxes)

    @Model.calculate(
        "lines",
        "lines__quantity",
        "lines__unit_price",
        "lines__taxes",
        "tax_rule",
        "entry",
        "entry__lines",
        "entry__lines__amount_residual",
    )
    async def compute_totals(self):
        """
        Compute totals for the invoice.
        total_due is derived from JEL amount_residual on receivable/payable lines.
        """
        total_amount = 0.0
        total_tax = 0.0
        await self.fetch_related("lines", "lines__taxes", "tax_rule")

        for line in self.lines:
            line_total = line.subtotal or 0
            total_amount += line_total
            mapped_taxes = await self._tax_rule_mapped_taxes(line.taxes)
            if mapped_taxes:
                tax_result = await get_model("Tax").compute_tax(mapped_taxes, line_total, False, totals_only=True)
                total_tax += tax_result["total"]
        self.subtotal = total_amount
        self.total_tax = total_tax
        self.total_amount = total_amount + total_tax

        # Derive total_due from JEL amount_residual on receivable/payable lines
        if self.entry:
            await self.fetch_related("entry", "entry__lines", "entry__lines__account")
            self.total_due = sum(
                abs(line.amount_residual or 0)
                for line in (self.entry.lines or [])
                if line.account and line.account.type in ("Receivable", "Payable")
            )
        else:
            self.total_due = self.total_amount

        self.amount_paid = self.total_amount - self.total_due

    @Model.calculate("total_due", "total_amount", "state")
    async def compute_payment_status(self):
        """
        Compute the payment status of the document.
        - Unpaid: No payments received (total_due == total_amount)
        - Partially Paid: Some payments received but balance remains
        - Paid: Fully paid (total_due <= 0)
        Only applies to Posted documents; Draft/Cancelled are always Unpaid.
        """
        from fullfinity.engine.utils import is_zero

        await self.fetch_related("currency")
        rounding = self.currency.rounding if self.currency else 0.01

        if self.state != "Posted":
            self.payment_status = "Unpaid"
        elif is_zero(self.total_due or 0, rounding=rounding):
            self.payment_status = "Paid"
        elif (self.total_amount or 0) > (self.total_due or 0):
            self.payment_status = "Partially Paid"
        else:
            self.payment_status = "Unpaid"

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
                credit_check = await self.contact.check_credit_limit(self.total_amount or 0)
                if credit_check["on_hold"]:
                    raise UserError(credit_check["message"])

        # Validate all required accounts exist before posting
        await self._validate_accounts_for_posting()

        await self.post_document()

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
            raise UserError(f"Journal '{self.journal.display_name}' must have a default account configured.")

        # Validate journal's default account is available for this company
        if self.journal.default_account.companies:
            company_ids = [c.id for c in self.journal.default_account.companies]
            if self.company.id not in company_ids:
                raise UserError(
                    f"Journal account '{self.journal.default_account.code}' is not available "
                    f"for company '{self.company.display_name}'. Please select a different journal."
                )

        # Lines and their relations are already prefetched by post()
        env = env_ctx.get()

        # Check line accounts and taxes (skip Section/Note lines)
        for idx, line in enumerate(self.lines, 1):
            if line.display_type != "Product":
                continue
            if not line.account:
                # Check if company defaults are configured
                CompanyConfig = get_model("CompanyConfig")
                if self.type in ["Customer Invoice", "Credit Note"]:
                    default_account = await CompanyConfig.get_value("default_income_account", self.company.id)
                    account_type = "Income"
                else:
                    default_account = await CompanyConfig.get_value("default_expense_account", self.company.id)
                    account_type = "Expense"

                if not default_account:
                    raise UserError(
                        f"Line {idx} ('{line.description or 'Unnamed'}') has no account. "
                        f"Please configure a Default {account_type} Account in Configuration → Invoicing, "
                        f"or set the account on the product's category."
                    )
                else:
                    raise UserError(f"Line {idx} ('{line.description or 'Unnamed'}') must have an account.")

            # Validate line account is available for this company
            if line.account.companies:
                company_ids = [c.id for c in line.account.companies]
                if self.company.id not in company_ids:
                    raise UserError(
                        f"Account '{line.account.code} - {line.account.name}' on line {idx} "
                        f"is not available for company '{self.company.display_name}'."
                    )

            # Validate tax distribution lines exist
            if line.taxes:
                for tax in line.taxes:
                    if not tax.distribution_lines:
                        raise UserError(f"Tax '{tax.name}' must have distribution lines configured.")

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

        if not self.journal:
            raise UserError("Journal is required to post this document.")

        # Only generate a new number if the document doesn't already have one
        # (e.g., when reposting a cancelled invoice, keep the original number)
        if not self.number or self.number == "Draft":
            # Use reversal_numbering_sequence for credit notes and debit notes
            if self.type in ["Credit Note", "Debit Note"]:
                if self.journal.reversal_numbering_sequence:
                    sequence = self.journal.reversal_numbering_sequence
                else:
                    # Fallback to regular sequence if no reversal sequence configured
                    sequence = self.journal.numbering_sequence
            else:
                sequence = self.journal.numbering_sequence

            with elevate():
                self.number = await sequence.generate_sequence(date=self.date)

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
            raise UserError(f"Unsupported document type: {record_type}")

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
        journal_vals = {
            "number": self.number,
            "date": self.date,
            "journal": self.journal.id,
            "state": "Draft",
            "reference": self.reference,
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

        # Lines and their relations are already prefetched by post()
        env = env_ctx.get()
        Tax = get_model("Tax")

        # Resolve the tax rule once for account/tax mapping.
        await self.fetch_related("tax_rule")
        tax_rule = self.tax_rule

        # Process Sales/Purchase and Tax Accounts per Line (skip Section/Note)
        for line in self.lines:
            if line.display_type != "Product":
                continue
            # Use the already-computed subtotal (stored field)
            line_record_amount = round_float(line.subtotal or 0, rounding=record_rounding)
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

            # Compute and track taxes, applying the tax rule so the
            # posted tax matches the document totals. compute_tax fetches each
            # tax's distribution lines itself, so mapped destination taxes are
            # handled without extra prefetching here.
            line_taxes = await self._tax_rule_mapped_taxes(line.taxes)
            if line_taxes:
                tax_result = await Tax.compute_tax(
                    line_taxes, line_record_amount, is_refund, company_id=self.company.id
                )
                for tax_line in tax_result["lines"]:
                    tax_record_amount = round_float(tax_line["amount"], rounding=record_rounding)
                    tax_base_amount = round_float(tax_line["base"], rounding=record_rounding)
                    tax_key = (tax_line["account"], tax_line["tax_id"])
                    bucket = tax_totals_record.get(tax_key)
                    if bucket is None:
                        bucket = {"amount": 0.0, "base": 0.0, "name": tax_line["tax"]}
                        tax_totals_record[tax_key] = bucket
                    bucket["amount"] += tax_record_amount
                    bucket["base"] += tax_base_amount

        # Create tax entries
        for (tax_account, tax_id), bucket in tax_totals_record.items():
            rounded_tax_record = round_float(bucket["amount"], rounding=record_rounding)
            rounded_tax_company = round_float(rounded_tax_record * exchange_rate, rounding=company_rounding)
            rounded_base_company = round_float(bucket["base"] * exchange_rate, rounding=company_rounding)

            counterpart_entries.append(
                {
                    "entry": journal_entry.id,
                    "account": tax_account,
                    debit_credit_key[1]: rounded_tax_company,
                    debit_credit_key[0]: 0.0,
                    "contact": accounting_contact_id,
                    "label": bucket["name"],
                    "currency": self.currency.id if self.currency else None,
                    "amount_currency": -rounded_tax_record if debit_credit_key[1] == "credit" else rounded_tax_record,
                    # Tax-return linkage: which tax this line is, and the base it taxed.
                    "tax": tax_id,
                    "tax_base": rounded_base_company,
                }
            )

        # Sum of all counterpart entries (revenue + tax lines)
        # This becomes the receivable/payable amount - guarantees balance by construction
        sum_counterparts_company = round_float(
            sum(e.get(debit_credit_key[1], 0) for e in counterpart_entries), rounding=company_rounding
        )
        sum_counterparts_record = round_float(
            sum(abs(e.get("amount_currency", 0)) for e in counterpart_entries), rounding=record_rounding
        )

        # Main Receivable / Payable Lines
        # Split by payment term installments if multiple term lines exist
        term_lines = []
        if self.payment_terms and self.payment_terms.lines:
            term_lines = sorted(self.payment_terms.lines, key=lambda x: x.sequence)

        if len(term_lines) > 1:
            # Multiple payment term lines → split receivable/payable into installments
            remaining_company = sum_counterparts_company
            remaining_record = sum_counterparts_record

            for idx, term_line in enumerate(term_lines):
                is_last = idx == len(term_lines) - 1

                if is_last:
                    # Last installment gets remainder to guarantee exact balance
                    inst_company = remaining_company
                    inst_record = remaining_record
                else:
                    pct = (term_line.percentage or 0) / 100
                    inst_company = round_float(sum_counterparts_company * pct, rounding=company_rounding)
                    inst_record = round_float(sum_counterparts_record * pct, rounding=record_rounding)
                    remaining_company -= inst_company
                    remaining_record -= inst_record

                inst_due_date = self.date + timedelta(days=term_line.days or 0)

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
        else:
            # Single line (or no payment terms) → one receivable/payable line
            # If a single payment term exists, compute due date from its days
            if term_lines:
                single_due_date = self.date + timedelta(days=term_lines[0].days or 0)
            else:
                single_due_date = self.due_date or self.date
            lines.append(
                {
                    "entry": journal_entry.id,
                    "account": receivable_payable_account.id,
                    "contact": accounting_contact_id,
                    debit_credit_key[0]: sum_counterparts_company,
                    debit_credit_key[1]: 0.0,
                    "label": self.number,
                    "currency": self.currency.id if self.currency else None,
                    "amount_currency": sum_counterparts_record
                    if debit_credit_key[0] == "debit"
                    else -sum_counterparts_record,
                    "due_date": single_due_date,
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

        # Bulk insert journal entry lines
        await get_model("JournalEntryLine").create(lines)

        # Post the journal entry if balanced
        await journal_entry.post()

        # Mark document as posted
        self.state = "Posted"
        self.entry = journal_entry
        await self.save()

    # async def post_invoice(self):
    #     """
    #     Post the journal entry for the invoice.
    #     """
    #     await self.fetch_related("journal", "journal__numbering_sequence", "company", "currency", "contact", "lines")

    #     rounding = self.currency.rounding  # This will be in format 0.01 (float)

    #     if not self.journal:
    #         raise ValueError("Journal is required to post an invoice.")

    #     with elevate():
    #         self.number = await self.journal.numbering_sequence.generate_sequence(date=self.date)

    #     receivable_account = await self.journal.fetch_related("default_account")
    #     receivable_account = receivable_account.default_account

    #     if not receivable_account:
    #         raise ValueError("The journal must have a default receivable account.")

    #     journal_vals = {
    #         "number": self.number,
    #         "date": self.date,
    #         "journal": self.journal.id,
    #         "company": self.company.id,
    #         "state": "Posted",
    #         "reference": self.reference,
    #         "narration": self.narration,
    #         "currency": self.currency
    #     }

    #     # Create the journal entry
    #     journal_entry = await get_model("JournalEntry").create(**journal_vals)

    #     lines = []

    #     # **Round total_amount before storing**
    #     rounded_total_amount = round(self.total_amount, len(str(rounding).split(".")[-1]))

    #     # Receivable Line (Debit)
    #     lines.append(
    #         {
    #             "entry": journal_entry.id,
    #             "account": receivable_account.id,
    #             "contact": self.contact.id,
    #             "debit": rounded_total_amount,
    #             "credit": 0.0,
    #             "label": self.number,
    #             "currency": self.currency.id if self.currency else None,
    #             "amount_currency": rounded_total_amount,
    #         }
    #     )

    #     tax_totals = defaultdict(float)

    #     # Process Sales and Tax Accounts per Invoice Line
    #     for line in self.lines:
    #         await line.fetch_related("account", "taxes")

    #         # **Round per line**
    #         line_total = round(line.quantity * line.unit_price, len(str(rounding).split(".")[-1]))

    #         # Sales Line (Credit)
    #         lines.append(
    #             {
    #                 "entry": journal_entry.id,
    #                 "account": line.account.id,
    #                 "credit": line_total,
    #                 "contact": self.contact.id,
    #                 "debit": 0.0,
    #                 "label": line.description,
    #                 "currency": self.currency.id if self.currency else None,
    #                 "amount_currency": -line_total,
    #             }
    #         )

    #         # Compute Taxes and keep them separate per tax name
    #         if line.taxes:
    #             tax_result = await get_model("Tax").compute_tax(line.taxes, line_total)

    #             for tax_line in tax_result["lines"]:
    #                 tax_amount = round(tax_line["amount"], len(str(rounding).split(".")[-1]))  # Round per line

    #                 tax_key = (tax_line["account"], tax_line["tax"])  # Unique per (Account, Tax Name)
    #                 tax_totals[tax_key] += tax_amount

    #     # Create a **separate** tax entry per (tax account, tax type)
    #     for (tax_account, tax_name), total_tax in tax_totals.items():
    #         rounded_total_tax = round(total_tax, len(str(rounding).split(".")[-1]))

    #         lines.append(
    #             {
    #                 "entry": journal_entry.id,
    #                 "account": tax_account,
    #                 "credit": rounded_total_tax,
    #                 "contact": self.contact.id,
    #                 "debit": 0.0,
    #                 "label": tax_name,
    #                 "currency": self.currency.id if self.currency else None,
    #                 "amount_currency": -rounded_total_tax,
    #             }
    #         )

    #     await get_model("JournalEntryLine").bulk_create(lines)

    #     # Post the journal entry if balanced
    #     await journal_entry.post()

    #     # Mark invoice as posted
    #     self.state = "Posted"
    #     self.entry = journal_entry
    #     await self.save()

    async def delete(cls, records):
        """
        Only allow deleting documents that have never been posted.
        Once a document has been assigned a number (posted), it cannot be deleted.
        """
        for record in records:
            if record.number and record.number != "Draft":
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
        """
        Cancel the invoice.
        Automatically deletes linked reconciliations and cancels orphan payments.
        """
        await self.fetch_related("entry", "entry__lines", "entry__lines__account")

        if self.entry:
            Reconciliation = get_model("Reconciliation")
            Payment = get_model("Payment")

            # Find receivable/payable JEL lines on this document's entry
            recv_line_ids = [
                l.id for l in (self.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
            ]

            if recv_line_ids:
                # Find all reconciliations involving these lines
                recons = (
                    await Reconciliation.filter(Q(debit_line__in=recv_line_ids) | Q(credit_line__in=recv_line_ids))
                    .prefetch_related("debit_line", "credit_line")
                    .all()
                )

                # Collect opposite JEL entry IDs to find related payments
                recv_id_set = set(recv_line_ids)
                opposite_entry_ids = set()
                for recon in recons:
                    dl_id = recon.debit_line.id
                    cl_id = recon.credit_line.id
                    opp = recon.credit_line if dl_id in recv_id_set else recon.debit_line
                    if opp:
                        await opp.fetch_related("entry")
                        if opp.entry:
                            opposite_entry_ids.add(opp.entry.id)

                # Delete all reconciliations
                for recon in recons:
                    await recon.delete()

                # Cancel orphan payments (payments whose JEL lines are now fully unreconciled)
                if opposite_entry_ids:
                    payments = await Payment.filter(
                        entry__in=list(opposite_entry_ids),
                        state="Posted",
                    ).all()
                    for payment in payments:
                        # Check if this payment has any remaining reconciliations
                        await payment.fetch_related("entry", "entry__lines")
                        pay_line_ids = [l.id for l in (payment.entry.lines or [])] if payment.entry else []
                        if pay_line_ids:
                            remaining = await Reconciliation.filter(
                                Q(debit_line__in=pay_line_ids) | Q(credit_line__in=pay_line_ids)
                            ).exists()
                            if not remaining:
                                payment.state = "Cancelled"
                                await payment.save()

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
        # Use elevate() to bypass _controlled_edits when updating computed fields
        with elevate():
            await self.compute_totals()
            await self.compute_payment_status()
            await self.save()

    async def action_view_entry(self):
        """Open the linked journal entry."""
        await self.fetch_related("entry")
        if not self.entry:
            raise UserError("No journal entry linked to this document.")
        return await get_action(
            model="JournalEntry",
            record_id=self.entry.id,
        )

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

    async def action_send_invoice(self):
        """Open the Send Message modal with the email template pre-selected."""
        if self.state != "Posted":
            raise UserError("Can only send posted documents.")

        if self.type not in ["Customer Invoice", "Credit Note"]:
            raise UserError("Can only send Customer Invoices and Credit Notes.")

        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="financial_document_send_template").first()

        # Include contact directly so frontend doesn't need to fetch
        await self.fetch_related("contact")
        contacts = []
        if self.contact:
            contacts.append(
                {
                    "id": self.contact.id,
                    "name": self.contact.name,
                    "email": self.contact.email,
                }
            )

        return {
            "type": "send_message",
            "model": "FinancialDocument",
            "record_id": self.id,
            "template_id": template.id if template else None,
            "contacts": contacts,
        }

    async def action_create_reversal(self):
        """
        Create a Credit Note from a Customer Invoice or a Debit Note from a Vendor Bill.
        Uses clone() to copy all lines and taxes from the source document.
        """
        if self.state != "Posted":
            raise UserError("Can only create reversals for posted documents.")

        # Determine reversal type
        type_mapping = {
            "Customer Invoice": "Credit Note",
            "Vendor Bill": "Debit Note",
        }
        if self.type not in type_mapping:
            raise UserError("Can only create reversals for Invoices and Bills.")

        reversal_type = type_mapping[self.type]
        source_number = self.number

        # Clone the document (clones all fields with clone=True, including lines and taxes)
        reversal = await self.clone()

        # Calculate due date from payment terms
        await reversal.fetch_related("payment_terms", "payment_terms__lines")
        today = date.today()
        due_date = today
        if reversal.payment_terms and reversal.payment_terms.lines:
            sorted_lines = sorted(reversal.payment_terms.lines, key=lambda x: x.days or 0)
            if sorted_lines:
                last_line = sorted_lines[-1]
                if last_line.days is not None:
                    due_date = today + timedelta(days=last_line.days)

        # Override fields for the reversal
        reversal.type = reversal_type
        reversal.date = today
        reversal.due_date = due_date
        reversal.reference = f"Reversal of {source_number}"
        reversal.source_document = source_number

        await reversal.save()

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

    related_documents_count = Integer(
        description="Related Documents Count",
        calculate="compute_related_documents_count",
        store=False,
    )

    @Model.calculate()
    async def compute_related_documents_count(self):
        """Count of related credit/debit notes for this invoice/bill."""
        for record in self:
            if not record.number or record.number == "Draft":
                record.related_documents_count = 0
                continue

            env = env_ctx.get()
            FinancialDocument = get_model("FinancialDocument")

            if record.type in ["Customer Invoice", "Vendor Bill"]:
                count = await FinancialDocument.filter(source_document=record.number).count()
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
            global_filter=f"Q(source_document__eq='{self.number}')",
        )

    async def action_view_source_document(self):
        """Navigate to view the source invoice/bill."""
        if not self.source_document:
            raise UserError("No source document linked.")

        env = env_ctx.get()
        FinancialDocument = get_model("FinancialDocument")
        source = await FinancialDocument.filter(number=self.source_document).first()

        if not source:
            raise UserError(f"Source document {self.source_document} not found.")

        # Determine action based on source type
        action_map = {
            "Customer Invoice": "financial_document_invoice_action",
            "Vendor Bill": "financial_document_bill_action",
        }
        action_identifier = action_map.get(source.type)

        if not action_identifier:
            raise UserError("Unknown source document type.")

        return await get_action(
            identifier=action_identifier,
            record_id=source.id,
        )

    @Model.calculate("lines", "lines__taxes", "lines__quantity", "lines__unit_price")
    async def compute_tax_breakdown(self):
        """
        Compute tax breakdown grouped by tax name.
        Returns JSON array: [{name, amount}]
        """
        # Batch prefetch lines with taxes to avoid N+1 queries
        await self.fetch_related("lines", "lines__taxes", "currency")

        # Helper to build currency data
        def get_currency_data(currency):
            if not currency:
                return None
            return {
                "symbol": currency.symbol,
                "position": currency.position,
                "rounding": float(currency.rounding) if currency.rounding else 0.01,
            }

        tax_totals = {}  # {tax_name: amount}

        for line in self.lines or []:
            # taxes already loaded from prefetch
            if line.taxes:
                line_total = (line.quantity or 0) * (line.unit_price or 0)
                tax_result = await get_model("Tax").compute_tax(line.taxes, line_total, False)
                for tax_line in tax_result.get("lines", []):
                    tax_name = tax_line.get("label") or tax_line.get("tax")
                    tax_totals[tax_name] = tax_totals.get(tax_name, 0) + tax_line.get("amount", 0)

        # Convert to array format
        result = [
            {"name": name, "amount": amount, "currency": get_currency_data(self.currency)}
            for name, amount in tax_totals.items()
        ]

        self.tax_breakdown = result

    @Model.calculate("entry", "entry__lines", "entry__lines__amount_residual")
    async def compute_payment_history(self):
        """
        Compute the payment history for display in LinkedRecords widget.
        Traces: document JEL → Reconciliation → opposite JEL → JournalEntry → Payment
        Returns JSON array: [{id, date, number, amount, payment_id, state}]
        """
        await self.fetch_related("entry", "entry__lines", "entry__lines__account", "currency")

        if not self.entry:
            self.payment_history = []
            return

        # Find receivable/payable lines on this document's entry
        recv_line_ids = [
            l.id for l in (self.entry.lines or []) if l.account and l.account.type in ("Receivable", "Payable")
        ]

        if not recv_line_ids:
            self.payment_history = []
            return

        # Find all reconciliations involving these lines
        Reconciliation = get_model("Reconciliation")
        recons = (
            await Reconciliation.filter(Q(debit_line__in=recv_line_ids) | Q(credit_line__in=recv_line_ids))
            .prefetch_related("debit_line", "credit_line", "currency")
            .all()
        )

        if not recons:
            self.payment_history = []
            return

        # Collect opposite line IDs and fetch their entries
        opposite_ids = set()
        recv_id_set = set(recv_line_ids)
        for recon in recons:
            dl_id = recon.debit_line.id
            cl_id = recon.credit_line.id
            opposite_ids.add(cl_id if dl_id in recv_id_set else dl_id)

        JEL = get_model("JournalEntryLine")
        opposite_lines = await JEL.filter(id__in=list(opposite_ids)).prefetch_related("entry").all()
        entry_ids = [l.entry.id for l in opposite_lines if l.entry]

        # Find payments linked to those journal entries
        Payment = get_model("Payment")
        payments = await Payment.filter(entry__in=entry_ids).prefetch_related("journal").all()
        payment_by_entry = {p.entry.id: p for p in payments}
        opp_line_map = {l.id: l for l in opposite_lines}

        def get_currency_data(currency):
            if not currency:
                return None
            return {
                "symbol": currency.symbol,
                "position": currency.position,
                "rounding": float(currency.rounding) if currency.rounding else 0.01,
            }

        history = []
        for recon in recons:
            dl_id = recon.debit_line.id
            cl_id = recon.credit_line.id
            opp_id = cl_id if dl_id in recv_id_set else dl_id
            opp_line = opp_line_map.get(opp_id)
            if not opp_line or not opp_line.entry:
                continue

            entry_id = opp_line.entry.id
            payment = payment_by_entry.get(entry_id)
            display_currency = recon.currency or self.currency

            if payment:
                history.append(
                    {
                        "id": recon.id,
                        "payment_id": payment.id,
                        "date": payment.date.isoformat() if payment.date else None,
                        "number": payment.number or "Draft",
                        "journal": payment.journal.display_name if payment.journal else "",
                        "amount": float(recon.amount or 0),
                        "state": payment.state,
                        "currency": get_currency_data(display_currency),
                    }
                )
            else:
                # Opposite side is not a payment (e.g., credit note application)
                history.append(
                    {
                        "id": recon.id,
                        "payment_id": None,
                        "date": recon.date.isoformat() if recon.date else None,
                        "number": opp_line.label or "Journal Entry",
                        "journal": "",
                        "amount": float(recon.amount or 0),
                        "state": "Matched",
                        "currency": get_currency_data(display_currency),
                    }
                )

        history.sort(key=lambda x: x["date"] or "", reverse=True)
        self.payment_history = history

    @Model.calculate("contact", "state", "type")
    async def compute_outstanding_credits(self):
        """
        Compute outstanding credits available from this contact.
        For Customer Invoice/Debit Note: shows Credit Notes + unallocated Receive payments
        For Vendor Bill/Credit Note: shows Debit Notes + unallocated Send payments
        Returns JSON array: [{id, date, number, total_amount, available, record_type, model}]
        """
        for record in self:
            if not record.contact or record.state != "Posted":
                record.outstanding_credits = []
                continue

            await record.fetch_related("contact", "currency", "company")

            FinancialDocument = get_model("FinancialDocument")
            Payment = get_model("Payment")

            # Determine which document types and payment types represent "credits"
            if record.type in ["Customer Invoice", "Debit Note"]:
                # Customer context: Credit Notes and Receive payments are credits
                credit_types = ["Credit Note"]
                payment_type = "Receive"
            elif record.type in ["Vendor Bill", "Credit Note"]:
                # Vendor context: Debit Notes and Send payments are credits
                credit_types = ["Debit Note"]
                payment_type = "Send"
            else:
                record.outstanding_credits = []
                continue

            contact_id = record.contact.id
            company_id = record.company.id

            result = []

            # Helper to build currency data from a currency object
            def get_currency_data(currency):
                if not currency:
                    return None
                return {
                    "symbol": currency.symbol,
                    "position": currency.position,
                    "rounding": float(currency.rounding) if currency.rounding else 0.01,
                }

            # 1. Find posted credit documents with remaining balance
            credits = (
                await FinancialDocument.filter(
                    contact__id__eq=contact_id,
                    company__id__eq=company_id,
                    type__in=credit_types,
                    state="Posted",
                    payment_status__in=["Unpaid", "Partially Paid"],
                )
                .prefetch_related("currency")
                .all()
            )

            for doc in credits:
                if doc.id == record.id:
                    continue  # Skip self
                available = float(doc.total_due or 0)
                if available > 0:
                    result.append(
                        {
                            "id": doc.id,
                            "date": doc.date.isoformat() if doc.date else None,
                            "number": doc.number,
                            "total_amount": float(doc.total_amount or 0),
                            "available": available,
                            "record_type": doc.type,
                            "model": "FinancialDocument",
                            "currency": get_currency_data(doc.currency),
                        }
                    )

            # 2. Find posted payments with unallocated balance
            # A payment has unallocated funds if its receivable/payable JEL line has nonzero amount_residual
            payments = (
                await Payment.filter(
                    contact__id__eq=contact_id,
                    company__id__eq=company_id,
                    type=payment_type,
                    state="Posted",
                )
                .prefetch_related("entry", "entry__lines", "entry__lines__account", "currency")
                .all()
            )

            for payment in payments:
                # Calculate unallocated from JEL amount_residual
                unallocated = 0
                if payment.entry:
                    for line in payment.entry.lines or []:
                        if line.account and line.account.type in ("Receivable", "Payable"):
                            unallocated += abs(line.amount_residual or 0)
                if unallocated > 0.001:
                    result.append(
                        {
                            "id": payment.id,
                            "date": payment.date.isoformat() if payment.date else None,
                            "number": payment.number or f"Payment #{payment.id}",
                            "total_amount": float(payment.total_amount or 0),
                            "available": unallocated,
                            "record_type": "Payment",
                            "model": "Payment",
                            "currency": get_currency_data(payment.currency),
                        }
                    )

            # Sort by date ascending (oldest first for FIFO application)
            result.sort(key=lambda x: x["date"] or "")
            record.outstanding_credits = result

    @Model.calculate("contact", "state", "type")
    async def compute_outstanding_debits(self):
        """
        Compute outstanding debits (unpaid invoices/bills) from this contact.
        For Credit Note: shows Customer Invoices + Debit Notes that can be offset
        For Debit Note: shows Vendor Bills + Credit Notes that can be offset
        Returns JSON array: [{id, date, number, total_amount, amount_due, record_type, model}]
        """
        for record in self:
            if not record.contact or record.state != "Posted":
                record.outstanding_debits = []
                continue

            await record.fetch_related("contact", "currency", "company")

            FinancialDocument = get_model("FinancialDocument")

            # Determine which document types represent "debits" for this document
            if record.type == "Credit Note":
                # Credit Note can offset Customer Invoices and Debit Notes
                debit_types = ["Customer Invoice", "Debit Note"]
            elif record.type == "Debit Note":
                # Debit Note can offset Vendor Bills and Credit Notes
                debit_types = ["Vendor Bill", "Credit Note"]
            else:
                record.outstanding_debits = []
                continue

            contact_id = record.contact.id
            company_id = record.company.id

            debits = (
                await FinancialDocument.filter(
                    contact__id__eq=contact_id,
                    company__id__eq=company_id,
                    type__in=debit_types,
                    state="Posted",
                    payment_status__in=["Unpaid", "Partially Paid"],
                )
                .prefetch_related("currency")
                .all()
            )

            # Helper to build currency data from a currency object
            def get_currency_data(currency):
                if not currency:
                    return None
                return {
                    "symbol": currency.symbol,
                    "position": currency.position,
                    "rounding": float(currency.rounding) if currency.rounding else 0.01,
                }

            result = []
            for doc in debits:
                if doc.id == record.id:
                    continue  # Skip self
                amount_due = float(doc.total_due or 0)
                if amount_due > 0:
                    result.append(
                        {
                            "id": doc.id,
                            "date": doc.date.isoformat() if doc.date else None,
                            "number": doc.number,
                            "total_amount": float(doc.total_amount or 0),
                            "amount_due": amount_due,
                            "record_type": doc.type,
                            "model": "FinancialDocument",
                            "currency": get_currency_data(doc.currency),
                        }
                    )

            # Sort by date ascending (oldest first)
            result.sort(key=lambda x: x["date"] or "")
            record.outstanding_debits = result

    async def action_view_payment(self, item_id=None, item=None, **kwargs):
        """
        Navigate to the payment record from payment history.
        Uses payment_id from item metadata if available.
        """
        payment_id = item.get("payment_id") if item else None

        if not payment_id:
            # Fallback: item_id is reconciliation ID, trace through JEL to find payment
            if not item_id:
                raise UserError("No payment specified.")
            Reconciliation = get_model("Reconciliation")
            recon = (
                await Reconciliation.filter(id=item_id)
                .prefetch_related("debit_line", "credit_line", "debit_line__entry", "credit_line__entry")
                .first()
            )
            if not recon:
                raise UserError("Reconciliation not found.")

            # Find payment linked to either side's journal entry
            Payment = get_model("Payment")
            for jel in [recon.debit_line, recon.credit_line]:
                if jel and jel.entry:
                    entry_id = jel.entry.id
                    payment = await Payment.filter(entry=entry_id).first()
                    if payment:
                        payment_id = payment.id
                        break

            if not payment_id:
                raise UserError("Payment not found.")

        return await get_action(
            model="Payment",
            record_id=payment_id,
        )

    async def action_unreconcile(self, item_id=None, **kwargs):
        """
        Remove a payment allocation (unreconcile).
        item_id is the reconciliation ID.
        """
        if not item_id:
            raise UserError("No reconciliation specified.")

        Reconciliation = get_model("Reconciliation")
        recon = await Reconciliation.filter(id=item_id).first()
        if not recon:
            raise UserError("Reconciliation not found.")

        # Unlink (delete) the reconciliation
        await recon.unlink()

        # Recompute document totals and payment status after unreconciliation
        with elevate():
            await self.compute_totals()
            await self.compute_payment_status()
            await self.save()

        return {"success": True, "message": "Payment allocation removed."}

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
        else:
            # Default to FinancialDocument - determine action based on type
            record_type = item.get("record_type") if item else "Credit Note"
            action_map = {
                "Credit Note": "financial_document_credit_note_action",
                "Debit Note": "financial_document_debit_note_action",
            }
            action = action_map.get(record_type, "financial_document_credit_note_action")

            return {
                "type": "action",
                "action": action,
                "target": "current",
                "res_id": item_id,
            }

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

        action_map = {
            "Customer Invoice": "financial_document_customer_invoice_action",
            "Vendor Bill": "financial_document_vendor_bill_action",
            "Credit Note": "financial_document_credit_note_action",
            "Debit Note": "financial_document_debit_note_action",
        }
        action = action_map.get(record_type, "financial_document_customer_invoice_action")

        return {
            "type": "action",
            "action": action,
            "target": "current",
            "res_id": item_id,
        }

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
