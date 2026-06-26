from fullfinity.engine.base import *
from fullfinity.engine.logging import logger
from datetime import date


class PurchaseReturn(Model):
    """A return to a vendor raised against a confirmed purchase order.

    Confirming a return issues a Debit Note (reversing the vendor bill — reduces
    what we owe) for the returned lines and asks inventory to ship the goods back.
    The physical return is a hook (`_restock`) — base purchase has no warehouse, so
    it is a no-op; the purchase_inventory bridge can override it.
    """

    _verbose_name = "Purchase Return"
    _name_field = "name"

    name = Char(max_length=50, description="Reference", required=True, default="Draft", clone=False)
    purchase_order = ManyToOne(
        "PurchaseOrder",
        related_name="returns",
        description="Purchase Order",
        required=True,
        on_delete="CASCADE",
    )
    vendor = ManyToOne("Contact", related_name="purchase_returns", description="Vendor", on_delete="RESTRICT")
    company = ManyToOne(
        "Company",
        related_name="purchase_returns",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    currency = ManyToOne("Currency", related_name="purchase_returns", description="Currency", on_delete="RESTRICT")
    return_date = Date(description="Return Date", required=True, default=lambda self: date.today())
    reason = Text(description="Reason")
    state = Selection(
        choices=["Draft", "Done", "Cancelled"],
        default="Draft",
        description="Status",
        clone=False,
    )
    debit_note = ManyToOne(
        "FinancialDocument",
        related_name="purchase_returns",
        description="Debit Note",
        on_delete="SET NULL",
    )
    lines = OneToMany("PurchaseReturnLine", related_name="purchase_return", description="Return Lines")

    async def create(cls, records):
        Sequence = get_model("Sequence")
        for record in records:
            if not record.get("name") or record.get("name") == "Draft":
                rdate = record.get("return_date") or date.today()
                if isinstance(rdate, str):
                    rdate = date.fromisoformat(rdate)
                record["name"] = await Sequence.get_next("purchase_return_sequence", rdate)
        return await super().create(records)

    async def action_confirm(self):
        if self.state != "Draft":
            raise UserError("Only draft returns can be confirmed.")
        await self.fetch_related("lines")
        product_lines = [l for l in (self.lines or []) if (l.quantity or 0) > 0]
        if not product_lines:
            raise UserError("Add at least one line with a positive quantity to return.")
        debit_note = await self._create_debit_note(product_lines)
        await self._restock(product_lines)
        await self.update(state="Done", debit_note=debit_note)
        return await get_action(model="PurchaseReturn", record_id=self.id)

    async def action_cancel(self):
        if self.state == "Done":
            raise UserError("Cannot cancel a completed return.")
        await self.update(state="Cancelled")

    async def action_view_debit_note(self):
        await self.fetch_related("debit_note")
        if not self.debit_note:
            raise UserError("No debit note generated yet.")
        return await get_action(model="FinancialDocument", record_id=self.debit_note.id)

    async def _create_debit_note(self, product_lines):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        Journal = get_model("Journal")

        await self.fetch_related("purchase_order", "vendor", "company", "currency")
        order = self.purchase_order
        await order.fetch_related("payment_terms", "tax_rule", "vendor", "currency")

        journal = await Journal.filter(type="Purchase", company=self.company).first()
        if not journal:
            raise UserError("No purchase journal configured for this company.")

        debit_note = await FinancialDocument.create(
            type="Debit Note",
            contact=self.vendor or order.vendor,
            company=self.company,
            currency=self.currency or order.currency,
            journal=journal,
            date=self.return_date or date.today(),
            due_date=self.return_date or date.today(),
            payment_terms=order.payment_terms,
            tax_rule=order.tax_rule,
            reference=f"Return {self.name} ({order.name})",
        )

        seq = 10
        for line in product_lines:
            await line.fetch_related("product_variant", "taxes")
            account = await self._expense_account(line)
            tax_ids = [["L", t.id] for t in (line.taxes or [])]
            description = line.description or (line.product_variant.name if line.product_variant else "Return")
            await FinancialDocumentLine.create(
                financial_document=debit_note,
                product=line.product_variant,
                description=description,
                quantity=line.quantity,
                unit_price=line.unit_price,
                account=account,
                taxes=tax_ids,
                sequence=seq,
            )
            seq += 10
        return debit_note

    async def _expense_account(self, line):
        """Expense account for a debit-note line: product category → company
        default → any expense account (mirrors the bill wizard)."""
        if line.product_variant:
            await line.fetch_related("product_variant__product__category")
            product = line.product_variant.product
            if product and product.category and product.category.expense_account:
                return product.category.expense_account

        Account = get_model("Account")
        Configuration = get_model("Configuration")
        account_id = await Configuration.get_config("default_expense_account", self.company.id)
        if account_id:
            account = await Account.filter(id=account_id).first()
            if account:
                return account

        account = await Account.filter(type="Expense", companies__in=[self.company]).first()
        if not account:
            raise UserError("No expense account configured. Please set up accounts in the Invoicing module.")
        return account

    async def _restock(self, product_lines):
        """Ship goods back to the vendor. No-op in base purchase (no warehouse);
        the purchase_inventory bridge can override to create a stock→vendor transfer."""
        logger.info(
            "PurchaseReturn %s confirmed; physical return skipped (no inventory module).",
            self.name,
        )


class PurchaseReturnLine(Model):
    _verbose_name = "Purchase Return Line"

    purchase_return = ManyToOne(
        "PurchaseReturn",
        related_name="lines",
        description="Return",
        required=True,
        on_delete="CASCADE",
    )
    purchase_order_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="return_lines",
        description="Order Line",
        on_delete="SET NULL",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_return_lines",
        description="Product",
        on_delete="RESTRICT",
    )
    description = Char(max_length=255, description="Description")
    quantity = Float(description="Quantity", default=0.0)
    unit_price = Monetary(default=0.0, description="Unit Price")
    taxes = ManyToMany(
        "Tax",
        through="FkPurchaseReturnLineTax",
        related_name="purchase_return_lines",
        description="Taxes",
    )
