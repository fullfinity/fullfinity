from fullfinity.engine.base import *
from datetime import date, timedelta
from dateutil.relativedelta import relativedelta


class RecurringInvoice(Model):
    """
    Template for recurring invoices. Creates invoices automatically based on schedule.
    """

    _verbose_name = "Recurring Invoice"
    _track = True
    _order_by = ["name ASC"]

    name = Char(
        max_length=255,
        description="Name",
        required=True,
    )
    contact = ManyToOne(
        "Contact",
        related_name="recurring_invoices",
        required=True,
        description="Customer",
        on_delete="CASCADE",
    )
    company = ManyToOne(
        "Company",
        related_name="recurring_invoices",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    journal = ManyToOne(
        "Journal",
        related_name="recurring_invoices",
        description="Journal",
        on_delete="SET NULL",
    )
    currency = ManyToOne(
        "Currency",
        related_name="recurring_invoices",
        description="Currency",
        on_delete="SET NULL",
    )
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="recurring_invoices",
        description="Payment Terms",
        on_delete="SET NULL",
    )
    type = Selection(
        choices=["Customer Invoice", "Vendor Bill"],
        default="Customer Invoice",
        description="Document Type",
        required=True,
    )
    lines = OneToMany(
        "RecurringInvoiceLine",
        related_name="recurring_invoice",
        description="Line Items",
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
        default=lambda self: date.today(),
    )
    end_date = Date(
        description="End Date",
        hint="Leave blank for no end date",
    )
    next_invoice_date = Date(
        description="Next Invoice Date",
        required=True,
        default=lambda self: date.today(),
    )

    # Status
    state = Selection(
        choices=["Draft", "Active", "Paused", "Done"],
        default="Draft",
        description="Status",
    )
    invoices_count = Integer(
        description="Invoices Generated",
        default=0,
        readonly=True,
    )
    last_invoice_date = Date(
        description="Last Invoice Date",
        readonly=True,
    )

    # Auto-posting option
    auto_post = Boolean(
        default=False,
        description="Auto-post Invoices",
        hint="Automatically post generated invoices",
    )

    async def action_start(self):
        """Activate the recurring invoice."""
        if self.state != "Draft":
            raise UserError("Only draft recurring invoices can be started.")
        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("At least one line item is required.")
        self.state = "Active"
        await self.save()

    async def action_pause(self):
        """Pause the recurring invoice."""
        if self.state != "Active":
            raise UserError("Only active recurring invoices can be paused.")
        self.state = "Paused"
        await self.save()

    async def action_resume(self):
        """Resume a paused recurring invoice."""
        if self.state != "Paused":
            raise UserError("Only paused recurring invoices can be resumed.")
        self.state = "Active"
        await self.save()

    async def action_stop(self):
        """Stop the recurring invoice permanently."""
        if self.state not in ["Active", "Paused"]:
            raise UserError("Only active or paused recurring invoices can be stopped.")
        self.state = "Done"
        await self.save()

    async def action_reset(self):
        """Reset to draft state."""
        if self.state != "Done":
            raise UserError("Only done recurring invoices can be reset to draft.")
        self.state = "Draft"
        await self.save()

    def _calculate_next_date(self, from_date: date) -> date:
        """Calculate the next invoice date based on frequency."""
        if self.frequency_unit == "Days":
            return from_date + timedelta(days=self.frequency)
        elif self.frequency_unit == "Weeks":
            return from_date + timedelta(weeks=self.frequency)
        elif self.frequency_unit == "Months":
            return from_date + relativedelta(months=self.frequency)
        elif self.frequency_unit == "Years":
            return from_date + relativedelta(years=self.frequency)
        return from_date

    async def generate_invoice(self) -> "FinancialDocument":
        """
        Generate an invoice from this recurring template.
        Returns the created invoice.
        """
        env = env_ctx.get()

        await self.fetch_related(
            "contact",
            "company",
            "journal",
            "currency",
            "payment_terms",
            "lines",
            "lines__product",
            "lines__account",
            "lines__taxes",
        )

        # Get the appropriate journal if not specified
        journal = self.journal
        if not journal:
            Journal = get_model("Journal")
            journal_type = "Sale" if self.type == "Customer Invoice" else "Purchase"
            journal = await Journal.filter(type=journal_type, company=self.company.id).first()

        if not journal:
            raise UserError(f"No {journal_type} journal found for company.")

        # Calculate due date from payment terms or default to invoice date
        invoice_date = self.next_invoice_date
        due_date = invoice_date
        if self.payment_terms:
            await self.payment_terms.fetch_related("lines")
            # Use the longest term for due date
            if self.payment_terms.lines:
                max_days = max(line.days for line in self.payment_terms.lines)
                due_date = invoice_date + timedelta(days=max_days)

        # Create the invoice
        invoice = await get_model("FinancialDocument").create(
            type=self.type,
            contact=self.contact.id,
            company=self.company.id,
            journal=journal.id,
            currency=self.currency.id if self.currency else None,
            payment_terms=self.payment_terms.id if self.payment_terms else None,
            date=invoice_date,
            due_date=due_date,
            reference=f"Recurring: {self.name}",
            recurring_invoice=self.id,
        )

        # Copy lines
        line_commands = []
        for line in self.lines:
            line_data = {
                "product": line.product.id if line.product else None,
                "description": line.description,
                "quantity": line.quantity,
                "unit_price": line.unit_price,
                "account": line.account.id,
            }
            line_commands.append(["C", line_data])

        await invoice.update(lines=line_commands)

        # Copy taxes for each line
        await invoice.fetch_related("lines")
        for i, inv_line in enumerate(invoice.lines):
            template_line = self.lines[i]
            if template_line.taxes:
                tax_commands = [["L", tax.id] for tax in template_line.taxes]
                await inv_line.update(taxes=tax_commands)

        # Auto-post if configured
        if self.auto_post:
            await invoice.post()

        # Update recurring invoice state
        self.invoices_count = (self.invoices_count or 0) + 1
        self.last_invoice_date = invoice_date
        self.next_invoice_date = self._calculate_next_date(invoice_date)

        # Check if we've reached the end date
        if self.end_date and self.next_invoice_date > self.end_date:
            self.state = "Done"

        await self.save()

        return invoice

    async def action_view_invoices(self):
        """Open the invoices this schedule has generated."""
        action_id = (
            "financial_document_vendor_bill_action"
            if self.type == "Vendor Bill"
            else "financial_document_customer_invoice_action"
        )
        return await get_action(
            identifier=action_id,
            global_filter=f"Q(recurring_invoice__eq={self.id})",
        )

    async def action_generate_invoice(self):
        """Action to manually generate an invoice."""
        if self.state not in ["Active", "Paused"]:
            raise UserError("Can only generate invoices from active or paused recurring invoices.")

        invoice = await self.generate_invoice()

        return await get_action(
            model="FinancialDocument",
            record_id=invoice.id,
        )

    async def cron_generate_invoices(cls):
        """
        Cron job to generate invoices for all active recurring invoices
        where next_invoice_date <= today.
        """
        env = env_ctx.get()
        today = date.today()

        recurring_invoices = await cls.filter(Q(state="Active") & Q(next_invoice_date__lte=today)).all()

        for rec in recurring_invoices:
            try:
                # Check end date
                if rec.end_date and today > rec.end_date:
                    rec.state = "Done"
                    await rec.save()
                    continue

                await rec.generate_invoice()
            except Exception:
                # Continue with other recurring invoices on error
                continue


class RecurringInvoiceLine(Model):
    """
    Line item template for recurring invoices.
    """

    _verbose_name = "Recurring Invoice Line"

    recurring_invoice = ManyToOne(
        "RecurringInvoice",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="recurring_invoice_lines",
        description="Product",
        on_delete="SET NULL",
    )
    description = Text(
        description="Description",
    )
    quantity = Float(
        description="Quantity",
        default=1.0,
        required=True,
    )
    unit_price = Monetary(
        description="Unit Price",
        default=0.0,
        required=True,
        currency_field="currency",
    )
    account = ManyToOne(
        "Account",
        related_name="recurring_invoice_lines",
        required=True,
        description="Account",
        on_delete="RESTRICT",
    )
    taxes = ManyToMany(
        "Tax",
        through="FkRecurringLineTax",
        related_name="recurring_invoice_lines",
        description="Taxes",
    )
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_subtotal",
        store=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="recurring_invoice_lines",
        description="Currency",
        store=False,
        related_field="recurring_invoice__currency",
        on_delete="SET NULL",
    )

    @Model.calculate("quantity", "unit_price")
    async def compute_subtotal(self):
        for record in self:
            record.subtotal = record.quantity * record.unit_price

    @Model.ui_effect("product")
    async def update_from_product(self):
        """
        When product is selected, populate description, price, and account.
        """
        await self.fetch_related("product", "recurring_invoice")
        if self.product:
            self.description = self.product.display_name

            if self.product.sale_price:
                self.unit_price = self.product.sale_price

            record_type = None
            if self.recurring_invoice:
                record_type = self.recurring_invoice.type

            await self.product.fetch_related("category")
            if self.product.category:
                category = self.product.category
                await category.fetch_related("income_account", "expense_account")

                if record_type == "Customer Invoice":
                    if category.income_account:
                        self.account = category.income_account
                elif record_type == "Vendor Bill":
                    if category.expense_account:
                        self.account = category.expense_account


class FkRecurringLineTax(Model):
    """Junction table for recurring invoice line taxes."""

    recurring_invoice_line = ManyToOne(
        "RecurringInvoiceLine",
        related_name="recurring_line_taxes",
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="tax_recurring_lines",
        on_delete="CASCADE",
    )
