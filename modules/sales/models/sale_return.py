from fullfinity.engine.base import *
from fullfinity.engine.logging import logger
from datetime import date


class SaleReturn(Model):
    """A customer return / RMA raised against a confirmed sales order.

    Confirming a return issues a Credit Note (refund) for the returned lines and
    asks inventory to bring the goods back into stock. The physical restock is a
    hook (`_restock`) — base sales has no warehouse, so it is a no-op here; the
    sale_inventory bridge overrides it to create a return transfer.
    """

    _verbose_name = "Sales Return"
    _name_field = "name"

    name = Char(max_length=50, description="Reference", required=True, default="Draft", clone=False)
    sale_order = ManyToOne(
        "SaleOrder",
        related_name="returns",
        description="Sales Order",
        required=True,
        on_delete="CASCADE",
    )
    contact = ManyToOne("Contact", related_name="sale_returns", description="Customer", on_delete="RESTRICT")
    company = ManyToOne(
        "Company",
        related_name="sale_returns",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    currency = ManyToOne("Currency", related_name="sale_returns", description="Currency", on_delete="RESTRICT")
    return_date = Date(description="Return Date", required=True, default=lambda self: date.today())
    reason = Text(description="Reason")
    state = Selection(
        choices=["Draft", "Done", "Cancelled"],
        default="Draft",
        description="Status",
        clone=False,
    )
    credit_note = ManyToOne(
        "FinancialDocument",
        related_name="sale_returns",
        description="Credit Note",
        on_delete="SET NULL",
    )
    lines = OneToMany("SaleReturnLine", related_name="sale_return", description="Return Lines")

    async def create(cls, records):
        Sequence = get_model("Sequence")
        for record in records:
            if not record.get("name") or record.get("name") == "Draft":
                rdate = record.get("return_date") or date.today()
                if isinstance(rdate, str):
                    rdate = date.fromisoformat(rdate)
                record["name"] = await Sequence.get_next("sale_return_sequence", rdate)
        return await super().create(records)

    async def action_confirm(self):
        if self.state != "Draft":
            raise UserError("Only draft returns can be confirmed.")
        await self.fetch_related("lines")
        product_lines = [l for l in (self.lines or []) if (l.quantity or 0) > 0]
        if not product_lines:
            raise UserError("Add at least one line with a positive quantity to return.")
        credit_note = await self._create_credit_note(product_lines)
        await self._restock(product_lines)
        await self.update(state="Done", credit_note=credit_note)
        return await get_action(model="SaleReturn", record_id=self.id)

    async def action_cancel(self):
        if self.state == "Done":
            raise UserError("Cannot cancel a completed return.")
        await self.update(state="Cancelled")

    async def action_view_credit_note(self):
        await self.fetch_related("credit_note")
        if not self.credit_note:
            raise UserError("No credit note generated yet.")
        return await get_action(model="FinancialDocument", record_id=self.credit_note.id)

    async def _create_credit_note(self, product_lines):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        Journal = get_model("Journal")

        await self.fetch_related("sale_order", "contact", "company", "currency")
        order = self.sale_order
        await order.fetch_related("payment_terms", "tax_rule", "user", "contact", "currency")

        journal = await Journal.filter(type="Sale", company=self.company).first()
        if not journal:
            raise UserError("No sales journal configured for this company.")

        credit_note = await FinancialDocument.create(
            type="Credit Note",
            contact=self.contact or order.contact,
            company=self.company,
            currency=self.currency or order.currency,
            journal=journal,
            date=self.return_date or date.today(),
            due_date=self.return_date or date.today(),
            payment_terms=order.payment_terms,
            tax_rule=order.tax_rule,
            reference=f"Return {self.name} ({order.name})",
            user=order.user,
        )

        seq = 10
        for line in product_lines:
            await line.fetch_related("product_variant", "taxes")
            account = await self._income_account(line)
            tax_ids = [["L", t.id] for t in (line.taxes or [])]
            description = line.description or (line.product_variant.name if line.product_variant else "Return")
            await FinancialDocumentLine.create(
                financial_document=credit_note,
                product=line.product_variant,
                description=description,
                quantity=line.quantity,
                unit_price=line.unit_price,
                account=account,
                taxes=tax_ids,
                sequence=seq,
            )
            seq += 10
        return credit_note

    async def _income_account(self, line):
        """Income account for a credit-note line: product category → company
        default → any income account (mirrors the invoice wizard)."""
        if line.product_variant:
            await line.fetch_related("product_variant__product__category")
            product = line.product_variant.product
            if product and product.category and product.category.income_account:
                return product.category.income_account

        Account = get_model("Account")
        Configuration = get_model("Configuration")
        account_id = await Configuration.get_config("default_income_account", self.company.id)
        if account_id:
            account = await Account.filter(id=account_id).first()
            if account:
                return account

        account = await Account.filter(type="Income", companies__in=[self.company]).first()
        if not account:
            raise UserError("No income account configured. Please set up accounts in the Invoicing module.")
        return account

    async def _restock(self, product_lines):
        """Return goods to stock. No-op in base sales (no warehouse); overridden by
        the sale_inventory bridge to create a customer→stock return transfer."""
        logger.info(
            "SaleReturn %s confirmed; physical restock skipped (no inventory module).",
            self.name,
        )


class SaleReturnLine(Model):
    _verbose_name = "Sales Return Line"

    sale_return = ManyToOne(
        "SaleReturn",
        related_name="lines",
        description="Return",
        required=True,
        on_delete="CASCADE",
    )
    sale_order_line = ManyToOne(
        "SaleOrderLine",
        related_name="return_lines",
        description="Order Line",
        on_delete="SET NULL",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="sale_return_lines",
        description="Product",
        on_delete="RESTRICT",
    )
    description = Char(max_length=255, description="Description")
    quantity = Float(description="Quantity", default=0.0)
    unit_price = Monetary(default=0.0, description="Unit Price")
    taxes = ManyToMany(
        "Tax",
        through="FkSaleReturnLineTax",
        related_name="sale_return_lines",
        description="Taxes",
    )
