from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError, ValidationError
from datetime import date


class CreateInvoiceWizard(Model):
    """Wizard to create invoices from sales orders."""

    _verbose_name = "Create Invoice"
    _transient = True

    # === Source ===
    order = ManyToOne(
        "SaleOrder",
        related_name="invoice_wizards",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )

    # === Invoice Options ===
    invoice_type = Selection(
        choices=["Regular", "Down Payment (Percentage)", "Down Payment (Fixed)"],
        default="Regular",
        description="Invoice Type",
        required=True,
    )

    # Down payment options
    down_payment_percentage = Float(
        description="Down Payment %",
        hint="Percentage of order total for down payment",
    )
    down_payment_amount = Monetary(
        description="Down Payment Amount",
        currency_field="currency",
        hint="Fixed amount for down payment",
    )

    # === Invoice Details ===
    invoice_date = Date(
        description="Invoice Date",
        default=lambda self: date.today(),
    )

    # === Related ===
    currency = ManyToOne(
        "Currency",
        related_name="invoice_wizards",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("invoice_type")
    async def on_invoice_type_change(self):
        """Clear irrelevant fields when invoice type changes."""
        if self.invoice_type == "Regular":
            self.down_payment_percentage = None
            self.down_payment_amount = None
        elif self.invoice_type == "Down Payment (Percentage)":
            self.down_payment_amount = None
            if not self.down_payment_percentage:
                self.down_payment_percentage = 10.0  # Default 10%
        elif self.invoice_type == "Down Payment (Fixed)":
            self.down_payment_percentage = None

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_create_invoice(self):
        """Create the invoice based on wizard settings."""
        await self.fetch_related(
            "order",
            "order__lines",
            "order__contact",
            "order__company",
            "order__currency",
            "order__invoice_address",
            "order__delivery_address",
            "order__user",
        )

        order = self.order
        if not order:
            raise UserError("No sales order specified.")

        if order.state != "Confirmed":
            raise UserError("Can only create invoices for confirmed orders.")

        if order.invoice_status == "Fully Invoiced":
            raise UserError("This order is already fully invoiced.")

        env = env_ctx.get()
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        # Create the invoice
        if self.invoice_type == "Regular":
            invoice = await self._create_regular_invoice(order, FinancialDocument, FinancialDocumentLine)
        else:
            invoice = await self._create_down_payment_invoice(order, FinancialDocument, FinancialDocumentLine)

        if not invoice:
            raise UserError("No invoiceable lines found.")

        # Return action to view the created invoice
        return await get_action(
            model="FinancialDocument",
            record_id=invoice.id,
        )

    async def _create_regular_invoice(self, order, FinancialDocument, FinancialDocumentLine):
        """Create a regular invoice from order lines."""
        env = env_ctx.get()
        from datetime import timedelta

        # Get default journal
        Journal = get_model("Journal")
        journal = await Journal.filter(
            type="Sale",
            company=order.company,
        ).first()

        if not journal:
            raise UserError("No sales journal configured for this company.")

        # Calculate due date from payment terms
        invoice_date = self.invoice_date or date.today()
        due_date = invoice_date
        if order.payment_terms:
            await order.payment_terms.fetch_related("lines")
            if order.payment_terms.lines:
                max_days = max(line.days or 0 for line in order.payment_terms.lines)
                due_date = invoice_date + timedelta(days=max_days)

        # Create invoice header
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=order.contact,
            different_address=order.different_address,
            invoice_address=order.invoice_address,
            delivery_address=order.delivery_address,
            company=order.company,
            currency=order.currency,
            journal=journal,
            date=invoice_date,
            due_date=due_date,
            payment_terms=order.payment_terms,
            tax_rule=order.tax_rule,
            reference=order.name,
            user=order.user,
        )

        # Build list of lines to invoice, smartly including sections/notes.
        # A Section is included only if at least one product line after it
        # (before the next section) will be invoiced. Notes within such a
        # group are also included.
        order_lines = list(order.lines or [])

        # First pass: determine which product lines will be invoiced
        invoiceable_indices = set()
        for i, line in enumerate(order_lines):
            if line.display_type != "Product":
                continue
            if order.invoice_policy == "Delivered Quantities":
                qty = (line.qty_delivered or 0.0) - (line.qty_invoiced or 0.0)
            else:
                qty = (line.quantity or 0.0) - (line.qty_invoiced or 0.0)
            if qty > 0:
                invoiceable_indices.add(i)

        if not invoiceable_indices:
            await invoice.delete()
            return None

        # Second pass: group lines by sections and determine which
        # sections/notes to include.
        # A section is included if it has at least one invoiceable product.
        # Notes before the first invoiceable product are queued; notes after
        # an invoiceable product are included immediately.
        include_indices = set(invoiceable_indices)
        current_section_idx = None
        section_has_invoiceable = False
        pending_notes = []

        for i, line in enumerate(order_lines):
            if line.display_type == "Section":
                current_section_idx = i
                section_has_invoiceable = False
                pending_notes = []
            elif line.display_type == "Note":
                if section_has_invoiceable:
                    include_indices.add(i)
                else:
                    pending_notes.append(i)
            elif line.display_type == "Product" and i in invoiceable_indices:
                section_has_invoiceable = True
                if current_section_idx is not None:
                    include_indices.add(current_section_idx)
                include_indices.update(pending_notes)
                pending_notes = []

        # Create invoice lines in sequence order
        lines_created = 0
        seq = 10

        for i, line in enumerate(order_lines):
            if i not in include_indices:
                continue

            if line.display_type in ("Section", "Note"):
                await FinancialDocumentLine.create(
                    financial_document=invoice,
                    display_type=line.display_type,
                    description=line.description,
                    sequence=seq,
                )
                seq += 10
            else:
                # Product line
                if order.invoice_policy == "Delivered Quantities":
                    qty_to_invoice = (line.qty_delivered or 0.0) - (line.qty_invoiced or 0.0)
                else:
                    qty_to_invoice = (line.quantity or 0.0) - (line.qty_invoiced or 0.0)

                account = await self._get_income_account(line, order)

                await line.fetch_related("taxes")
                tax_ids = [["L", t.id] for t in (line.taxes or [])]

                inv_line = await FinancialDocumentLine.create(
                    financial_document=invoice,
                    product=line.product_variant,
                    description=line.description,
                    quantity=qty_to_invoice,
                    unit_price=line.unit_price,
                    account=account,
                    taxes=tax_ids,
                    sequence=seq,
                )

                await line.update(invoice_lines=[["L", inv_line.id]])
                lines_created += 1
                seq += 10

        if lines_created == 0:
            await invoice.delete()
            return None

        # Net off any posted, not-yet-applied down payments for this order. Each is
        # deducted with a negative line that mirrors the down-payment invoice line
        # (same liability account + taxes), so both the base and the tax net correctly
        # and the customer is billed only the remaining balance.
        await self._apply_down_payments(order, invoice, FinancialDocumentLine, seq)

        return invoice

    async def _apply_down_payments(self, order, invoice, FinancialDocumentLine, seq):
        """Append negative netting lines for the order's outstanding down payments."""
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")
        down_payments = await SaleOrderDownPayment.filter(order=order.id, applied=False).all()
        if not down_payments:
            return

        applied = []
        for dp in down_payments:
            await dp.fetch_related("invoice")
            dp_inv = dp.invoice
            if not dp_inv or dp_inv.state != "Posted":
                continue  # only realised advances are netted

            dp_lines = await FinancialDocumentLine.filter(financial_document=dp_inv.id).all()
            for dpl in dp_lines:
                if dpl.display_type and dpl.display_type != "Product":
                    continue
                await dpl.fetch_related("taxes", "account")
                tax_ids = [["L", t.id] for t in (dpl.taxes or [])]
                await FinancialDocumentLine.create(
                    financial_document=invoice,
                    description=f"Down payment deducted — {dpl.description}",
                    quantity=dpl.quantity or 1.0,
                    unit_price=-(dpl.unit_price or 0.0),
                    account=dpl.account,
                    taxes=tax_ids,
                    sequence=seq,
                )
                seq += 10
            applied.append(dp)

        for dp in applied:
            await dp.update(applied=True)

    async def _create_down_payment_invoice(self, order, FinancialDocument, FinancialDocumentLine):
        """Create a down payment invoice."""
        env = env_ctx.get()
        from datetime import timedelta

        # Calculate down payment amount
        if self.invoice_type == "Down Payment (Percentage)":
            if not self.down_payment_percentage or self.down_payment_percentage <= 0:
                raise UserError("Please specify a valid down payment percentage.")
            amount = (order.total or 0.0) * (self.down_payment_percentage / 100)
            description = f"Down Payment ({self.down_payment_percentage}%)"
        else:  # Fixed amount
            if not self.down_payment_amount or self.down_payment_amount <= 0:
                raise UserError("Please specify a valid down payment amount.")
            amount = self.down_payment_amount
            description = f"Down Payment"

        # Get default journal
        Journal = get_model("Journal")
        journal = await Journal.filter(
            type="Sale",
            company=order.company,
        ).first()

        if not journal:
            raise UserError("No sales journal configured for this company.")

        # Get down payment account (or default income account)
        account = await self._get_down_payment_account(order)

        # Calculate due date from payment terms
        invoice_date = self.invoice_date or date.today()
        due_date = invoice_date
        if order.payment_terms:
            await order.payment_terms.fetch_related("lines")
            if order.payment_terms.lines:
                max_days = max(line.days or 0 for line in order.payment_terms.lines)
                due_date = invoice_date + timedelta(days=max_days)

        # Create invoice header
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=order.contact,
            different_address=order.different_address,
            invoice_address=order.invoice_address,
            delivery_address=order.delivery_address,
            company=order.company,
            currency=order.currency,
            journal=journal,
            date=invoice_date,
            due_date=due_date,
            payment_terms=order.payment_terms,
            tax_rule=order.tax_rule,
            reference=f"{order.name} - Down Payment",
            user=order.user,
        )

        # Get taxes from order (use first line's taxes or default)
        taxes = []
        for line in order.lines or []:
            if line.display_type == "Product" and line.taxes:
                await line.fetch_related("taxes")
                taxes = [["L", t.id] for t in (line.taxes or [])]
                break

        # Create single down payment line
        await FinancialDocumentLine.create(
            financial_document=invoice,
            description=description,
            quantity=1,
            unit_price=amount,
            account=account,
            taxes=taxes,
        )

        # Record the down payment against the order so the final invoice can net it off.
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")
        await SaleOrderDownPayment.create(order=order, invoice=invoice, applied=False)

        return invoice

    async def _get_income_account(self, line, order):
        """Get the income account for an invoice line."""
        env = env_ctx.get()

        # Try to get account from product category
        if line.product_variant:
            await line.fetch_related(
                "product_variant", "product_variant__product", "product_variant__product__category"
            )
            product = line.product_variant.product
            if product and product.category:
                category = product.category
                if category.income_account:
                    return category.income_account

        # Fall back to company default from Configuration
        company_id = order.company.id
        Configuration = get_model("Configuration")
        account_id = await Configuration.get_config("default_income_account", company_id)
        if account_id:
            Account = get_model("Account")
            account = await Account.filter(id=account_id).first()
            if account:
                return account

        # Last resort - find any income account
        Account = get_model("Account")
        account = await Account.filter(
            type="Income",
            companies__in=[order.company],
        ).first()

        if not account:
            raise UserError("No income account configured. Please set up accounts in the Invoicing module.")

        return account

    async def _get_down_payment_account(self, order):
        """Get the dedicated liability account that holds customer down payments until
        the final invoice nets them off.

        A customer advance is unearned revenue, so it must sit in a specific
        down-payment liability account. There is no safe heuristic for this — any other
        account (income, tax payable, a loan, …) would mis-state the books — so it must
        be configured explicitly; otherwise we fail clearly.
        """
        Account = get_model("Account")
        Configuration = get_model("Configuration")

        account_id = await Configuration.get_config("default_downpayment_account", order.company.id)
        if account_id:
            account = await Account.filter(id=account_id).first()
            if account:
                return account

        # Make the error actionable: the toast shows an "Open Invoicing Settings" button
        # that navigates to the configuration screen where the Down Payment Account is set.
        raise UserError(
            "No down-payment account configured. Set a Down Payment Account "
            "(a Current Liability) in Invoicing settings before invoicing a down payment.",
            action={
                "type": "window_action",
                "identifier": "configuration_invoicing_setup_action",
                "label": "Open Invoicing Settings",
            },
        )

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("down_payment_percentage")
    def validate_percentage(self):
        """Ensure percentage is valid."""
        if self.invoice_type == "Down Payment (Percentage)":
            if not self.down_payment_percentage or self.down_payment_percentage <= 0:
                raise ValidationError("Down payment percentage must be greater than 0.")
            if self.down_payment_percentage > 100:
                raise ValidationError("Down payment percentage cannot exceed 100%.")

    @Model.validate("down_payment_amount")
    def validate_amount(self):
        """Ensure amount is valid."""
        if self.invoice_type == "Down Payment (Fixed)":
            if not self.down_payment_amount or self.down_payment_amount <= 0:
                raise ValidationError("Down payment amount must be greater than 0.")
