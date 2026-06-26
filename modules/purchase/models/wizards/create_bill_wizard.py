from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from datetime import date, timedelta


class CreateBillWizard(Model):
    """Wizard to create vendor bills from purchase orders."""

    _verbose_name = "Create Bill"
    _transient = True

    # === Source ===
    order = ManyToOne(
        "PurchaseOrder",
        related_name="bill_wizards",
        required=True,
        description="Purchase Order",
        on_delete="CASCADE",
    )

    # === Bill Details ===
    bill_date = Date(
        description="Bill Date",
        default=lambda self: date.today(),
    )
    vendor_reference = Char(
        max_length=255,
        description="Vendor Reference",
        hint="Vendor's bill/invoice number",
    )

    # === Related ===
    currency = ManyToOne(
        "Currency",
        related_name="bill_wizards",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_create_bill(self):
        """Create the vendor bill based on wizard settings."""
        await self.fetch_related(
            "order",
            "order__lines",
            "order__vendor",
            "order__company",
            "order__currency",
        )

        order = self.order
        if not order:
            raise UserError("No purchase order specified.")

        if order.state != "Purchase Order":
            raise UserError("Can only create bills for confirmed purchase orders.")

        if order.bill_status == "Fully Billed":
            raise UserError("This order is already fully billed.")

        env = env_ctx.get()
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        # Get purchase journal
        Journal = get_model("Journal")
        journal = await Journal.filter(
            type="Purchase",
            company=order.company,
        ).first()

        if not journal:
            raise UserError("No purchase journal configured for this company.")

        # Calculate due date from payment terms
        bill_date = self.bill_date or date.today()
        due_date = bill_date
        if order.payment_terms:
            await order.payment_terms.fetch_related("lines")
            if order.payment_terms.lines:
                max_days = max(line.days or 0 for line in order.payment_terms.lines)
                due_date = bill_date + timedelta(days=max_days)

        # Create vendor bill header
        bill = await FinancialDocument.create(
            type="Vendor Bill",
            contact=order.vendor,
            company=order.company,
            currency=order.currency,
            journal=journal,
            date=bill_date,
            due_date=due_date,
            payment_terms=order.payment_terms,
            tax_rule=order.tax_rule,
            reference=self.vendor_reference or order.name,
        )

        # Create bill lines from order lines
        lines_created = 0

        for line in order.lines or []:
            if line.display_type != "Product":
                continue

            # Delegate to the order's own billable-qty calculation so that
            # the inventory module's "Received Quantities" override is honored
            # without this wizard needing to know about receipts.
            billable = await order._get_billable_qty(line)
            qty_to_bill = billable - (line.qty_billed or 0.0)

            if qty_to_bill <= 0:
                continue

            # Get expense account
            account = await self._get_expense_account(line, order)

            # Create bill line
            await line.fetch_related("taxes")
            tax_ids = [["L", t.id] for t in (line.taxes or [])]

            bill_line = await FinancialDocumentLine.create(
                financial_document=bill,
                product=line.product_variant,
                description=line.description,
                quantity=qty_to_bill,
                unit_price=line.unit_price,
                account=account,
                taxes=tax_ids,
            )

            # Link purchase line to bill line via M2M command
            await line.update(bill_lines=[["L", bill_line.id]])

            lines_created += 1

        if lines_created == 0:
            await bill.delete()
            return None

        return await get_action(
            model="FinancialDocument",
            record_id=bill.id,
        )

    async def _get_expense_account(self, line, order):
        """Get the expense account for a bill line."""
        env = env_ctx.get()

        # Try to get account from product category
        if line.product_variant:
            await line.fetch_related(
                "product_variant",
                "product_variant__product",
                "product_variant__product__category",
            )
            product = line.product_variant.product
            if product and product.category:
                category = product.category
                if category.expense_account:
                    return category.expense_account

        # Fall back to company default from Configuration
        company_id = order.company.id
        Configuration = get_model("Configuration")
        account_id = await Configuration.get_config("default_expense_account", company_id)
        if account_id:
            Account = get_model("Account")
            account = await Account.filter(id=account_id).first()
            if account:
                return account

        # Last resort - find any expense account
        Account = get_model("Account")
        account = await Account.filter(
            type="Expense",
            companies__in=[order.company],
        ).first()

        if not account:
            raise UserError("No expense account configured. Please set up accounts in the Invoicing module.")

        return account
