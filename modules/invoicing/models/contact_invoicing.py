from fullfinity.engine.base import *


class ContactInvoicing(Model):
    """
    Extends Contact with invoicing-related balance fields.
    """

    __inherit__ = "Contact"

    # Tax rule for tax mapping
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="contacts",
        description="Tax Rule",
        hint="Apply specific tax rules to this contact",
        on_delete="SET NULL",
    )

    # Payment terms - used as defaults when creating invoices/bills
    customer_payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="customer_contacts",
        description="Customer Payment Terms",
        hint="Default payment terms for customer invoices. If this contact has a parent company, the parent's terms will be used.",
        on_delete="SET NULL",
    )
    vendor_payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="vendor_contacts",
        description="Vendor Payment Terms",
        hint="Default payment terms for vendor bills. If this contact has a parent company, the parent's terms will be used.",
        on_delete="SET NULL",
    )
    vendor_currency = ManyToOne(
        "Currency",
        related_name="supplier_contacts",
        description="Vendor Currency",
        store=True,
        on_delete="SET NULL",
    )
    active_currency = ManyToOne(
        "Currency",
        related_name="active_currency_contacts",
        description="Active Currency",
        store=False,
        calculate="compute_active_currency",
        on_delete="SET NULL",
    )

    async def compute_active_currency(self):
        """Get the currency of the user's default company."""
        env = env_ctx.get()
        company_id = env.default_company_id
        if company_id:
            Company = get_model("Company")
            company = await Company.filter(id=company_id).prefetch_related("currency").first()
            if company and company.currency:
                self.active_currency = company.currency
                return
        self.active_currency = None

    # Credit limit settings
    credit_limit = Monetary(
        description="Credit Limit",
        default=0.0,
        hint="Maximum credit allowed for this customer (0 = no limit)",
        currency_field="active_currency",
    )
    credit_limit_on_hold = Boolean(
        default=False,
        description="On Credit Hold",
        hint="Manually put customer on credit hold",
    )

    # Computed balance fields (not stored - calculated on demand)
    # All share compute_balances so the framework calls it only once
    credit_available = Monetary(
        description="Available Credit",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )
    receivable_balance = Monetary(
        description="Receivable Balance",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )
    payable_balance = Monetary(
        description="Payable Balance",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )
    total_invoiced = Monetary(
        description="Total Invoiced",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )
    total_billed = Monetary(
        description="Total Billed",
        calculate="compute_balances",
        store=False,
        currency_field="active_currency",
    )

    async def compute_balances(self):
        """
        Compute receivable and payable balances for this contact.
        - Receivable: Outstanding amount on customer invoices (in company currency)
        - Payable: Outstanding amount on vendor bills (in company currency)

        Uses journal entry lines as the source of truth for accurate multi-currency
        balance calculation, since journal entries store amounts in company base currency.

        Filters by active company for multi-company data isolation.
        """
        env = env_ctx.get()
        JournalEntryLine = get_model("JournalEntryLine")
        FinancialDocument = get_model("FinancialDocument")

        # Get active company IDs for multi-company filtering
        company_ids = env.active_company_ids
        if company_ids:
            company_filter = Q(company__in=company_ids)
        else:
            company_filter = Q()

        # Base filters
        contact_filter = Q(contact=self) & company_filter
        receivable_filter = contact_filter & Q(account__type="Receivable") & Q(entry__state="Posted")
        payable_filter = contact_filter & Q(account__type="Payable") & Q(entry__state="Posted")

        # Use SQL SUM aggregation instead of fetching all records
        receivable_debit = await JournalEntryLine.filter(receivable_filter).sum("debit")
        receivable_credit = await JournalEntryLine.filter(receivable_filter).sum("credit")
        payable_debit = await JournalEntryLine.filter(payable_filter).sum("debit")
        payable_credit = await JournalEntryLine.filter(payable_filter).sum("credit")

        total_invoiced = await FinancialDocument.filter(
            contact_filter & Q(state="Posted") & Q(type__in=["Customer Invoice", "Debit Note"])
        ).sum("amount_company_currency")
        total_billed = await FinancialDocument.filter(
            contact_filter & Q(state="Posted") & Q(type__in=["Vendor Bill", "Credit Note"])
        ).sum("amount_company_currency")

        self.receivable_balance = max(0, (receivable_debit or 0) - (receivable_credit or 0))
        self.payable_balance = max(0, (payable_credit or 0) - (payable_debit or 0))
        self.total_invoiced = total_invoiced or 0
        self.total_billed = total_billed or 0

        # Credit available (0 if no credit limit set)
        if self.credit_limit and self.credit_limit > 0:
            self.credit_available = max(0, self.credit_limit - self.receivable_balance)
        else:
            self.credit_available = 0.0

    async def check_credit_limit(self, new_amount: float = 0) -> dict:
        """
        Check if customer would exceed credit limit with a new amount.

        Args:
            new_amount: Additional amount to be added (e.g., new invoice amount)

        Returns:
            dict with:
                - exceeded: True if credit limit would be exceeded
                - on_hold: True if customer is manually on credit hold
                - message: Warning message if applicable
                - credit_limit: The credit limit
                - current_receivable: Current outstanding receivables
                - available: Available credit before new amount
        """
        result = {
            "exceeded": False,
            "on_hold": False,
            "message": None,
            "credit_limit": self.credit_limit or 0,
            "current_receivable": 0,
            "available": 0,
        }

        # Check manual credit hold
        if self.credit_limit_on_hold:
            result["on_hold"] = True
            result["message"] = f"{self.display_name} is on credit hold."
            return result

        # No credit limit set (0 means unlimited)
        if not self.credit_limit or self.credit_limit <= 0:
            return result

        # Calculate current receivables
        await self.compute_balances()
        result["current_receivable"] = self.receivable_balance
        result["available"] = max(0, self.credit_limit - self.receivable_balance)

        # Check if adding new amount would exceed limit
        new_total = self.receivable_balance + new_amount
        if new_total > self.credit_limit:
            result["exceeded"] = True
            over_by = new_total - self.credit_limit
            result["message"] = (
                f"This would exceed {self.display_name}'s credit limit of "
                f"{self.credit_limit:.2f} by {over_by:.2f}. "
                f"Current receivables: {self.receivable_balance:.2f}"
            )

        return result

    async def action_view_invoices(self):
        """Open a view showing all invoices for this contact."""
        action = await get_model("WindowAction").filter(identifier="financial_document_customer_invoice_action").first()
        if action:
            return await get_action(
                action.id, global_filter=f"Q(contact__eq={self.id})", ctx={"default_contact": self.id}
            )

    async def action_view_bills(self):
        """Open a view showing all bills for this contact."""
        action = await get_model("WindowAction").filter(identifier="financial_document_vendor_bill_action").first()
        if action:
            return await get_action(
                action.id, global_filter=f"Q(contact__eq={self.id})", ctx={"default_contact": self.id}
            )

    async def action_view_open_invoices(self):
        """Open a view showing unpaid invoices for this contact."""
        action = await get_model("WindowAction").filter(identifier="financial_document_customer_invoice_action").first()
        if action:
            return await get_action(
                action.id,
                global_filter=f"Q(contact__eq={self.id}) & Q(state__eq='Posted') & Q(total_due__gt=0)",
                ctx={"default_contact": self.id},
            )

    async def action_view_open_bills(self):
        """Open a view showing unpaid bills for this contact."""
        action = await get_model("WindowAction").filter(identifier="financial_document_vendor_bill_action").first()
        if action:
            return await get_action(
                action.id,
                global_filter=f"Q(contact__eq={self.id}) & Q(state__eq='Posted') & Q(total_due__gt=0)",
                ctx={"default_contact": self.id},
            )

    async def get_customer_payment_terms(self):
        """
        Get effective customer payment terms.
        If this contact has a parent company, use the parent's payment terms.
        """
        await self.fetch_related("parent", "customer_payment_terms")

        # If contact has parent company, use parent's payment terms
        if self.parent:
            await self.parent.fetch_related("customer_payment_terms")
            if self.parent.customer_payment_terms:
                return self.parent.customer_payment_terms

        # Otherwise use this contact's payment terms
        return self.customer_payment_terms

    async def get_vendor_payment_terms(self):
        """
        Get effective vendor payment terms.
        If this contact has a parent company, use the parent's payment terms.
        """
        await self.fetch_related("parent", "vendor_payment_terms")

        # If contact has parent company, use parent's payment terms
        if self.parent:
            await self.parent.fetch_related("vendor_payment_terms")
            if self.parent.vendor_payment_terms:
                return self.parent.vendor_payment_terms

        # Otherwise use this contact's payment terms
        return self.vendor_payment_terms
