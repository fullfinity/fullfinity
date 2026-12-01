# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError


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
        default=lambda self: company_today(),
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

    async def _default_get(cls, context: dict = None) -> dict:
        """Start the Vendor Reference from the one already recorded on the order.

        The buyer usually types the vendor's reference on the order when it is known (it
        is the field the order form offers for it), and the bill is where it matters —
        starting blank made the bill fall back to OUR order number instead.
        """
        defaults = await super()._default_get(context or {})
        context = context or {}
        order_id = context.get("active_id") or context.get("default_order")
        if not order_id or defaults.get("vendor_reference"):
            return defaults
        PurchaseOrder = get_model("PurchaseOrder")
        order = await PurchaseOrder.filter(id=order_id).first()
        if order and order.vendor_reference:
            defaults["vendor_reference"] = order.vendor_reference
        return defaults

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
        if order.bill_status != "To Bill":
            raise UserError(await order._nothing_to_bill_message())

        env = env_ctx.get()
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        # Resolve the Purchase journal without forcing setup: the company's own → the
        # shipped company-less one. Only raise if no Purchase journal exists at all.
        Journal = get_model("Journal")
        journal = await Journal.resolve_default(order.company_id, "Purchase")

        if not journal:
            raise UserError("No purchase journal configured for this company.")

        # The due date follows the payment terms on the bill itself
        # (FinancialDocument.compute_due_date).
        bill_date = self.bill_date or await company_today(order.company_id)

        # Billing a confirmed PO is an authorized action, but the vendor bill is an
        # invoicing-domain document (FinancialDocument/Line — invoicing_admin/bookkeeper
        # only). A purchase_user isn't an invoicing user, so mint the bill as a system
        # consequence rather than granting purchase users invoice-create.
        with elevate():
            # Create vendor bill header
            bill = await FinancialDocument.create(
                type="Vendor Bill",
                contact=order.vendor,
                company=order.company,
                currency=order.currency,
                journal=journal,
                date=bill_date,
                payment_terms=order.payment_terms,
                tax_rule=order.tax_rule,
                reference=self.vendor_reference or order.vendor_reference or order.name,
            )

            # Create bill lines from order lines
            lines_created = 0

            for line in order.lines or []:
                if line.display_type != "Product":
                    continue

                # Delegate to the order's billable-qty seam, which resolves the
                # basis per line (the product's policy, then the order's) and lets
                # the inventory module answer "Received Quantities" from receipts
                # without this wizard needing to know about either.
                billable = await order._get_billable_qty(line)
                qty_to_bill = billable - line.qty_billed

                if qty_to_bill <= 0:
                    continue

                # Get expense account
                account = await self._get_expense_account(line, order)

                # Create bill line
                await line.fetch_related("taxes")
                tax_ids = [["link", t.id] for t in (line.taxes or [])]

                bill_line = await FinancialDocumentLine.create(
                    financial_document=bill,
                    product=line.product_variant,
                    description=line.description,
                    quantity=qty_to_bill,
                    # The order line's own unit — often the vendor's purchase unit (a
                    # Box of 12), which is what the billed quantity and unit price are in.
                    uom=line.uom_id,
                    unit_price=line.unit_price,
                    account=account,
                    taxes=tax_ids,
                )

                # Link purchase line to bill line via M2M command
                await line.update(bill_lines=[["link", bill_line.id]])

                lines_created += 1

            if lines_created == 0:
                # The status said there was something to bill, but no line had a quantity
                # left — say why rather than closing on nothing.
                await bill.delete()
                raise UserError(await order._nothing_to_bill_message())

        return await open_created("FinancialDocument", bill.id,
                                  t("Draft bill created for {order}.", order=order.name))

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

        # No category account -> resolve the default_expense role (mapping → chart);
        # raises a clear "Key Accounts" error only if the chart has no expense account.
        return await get_model("Account").resolve_role(
            "default_expense", company_id=order.company.id
        )
