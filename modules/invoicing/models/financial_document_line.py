from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.logging import setup_logger

logger = setup_logger()


class FinancialDocumentLine(Model):
    _verbose_name = "Invoice Line"
    _order_by = ["sequence ASC", "id ASC"]

    financial_document = ManyToOne(
        "FinancialDocument",
        related_name="lines",
        required=True,
        description="Invoice",
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Line Type ===
    display_type = Selection(
        choices=["Product", "Section", "Note"],
        default="Product",
        description="Line Type",
    )

    product = ManyToOne(
        "ProductVariant",
        related_name="financial_document_lines",
        description="Product",
        on_delete="SET NULL",
    )
    description = Text(
        description="Description",
        required=True,
    )
    quantity = Float(
        description="Quantity",
        default=1.0,
        precision="uom__rounding",
    )
    uom = ManyToOne(
        "UoM",
        related_name="financial_document_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
    )
    unit_price = Monetary(description="Unit Price", default=0.0, currency_field="currency")
    discount = Float(
        description="Discount",
        default=0.0,
    )
    account = ManyToOne(
        "Account",
        related_name="financial_document_lines",
        description="Account",
        on_delete="RESTRICT",
    )
    taxes = ManyToMany(
        "Tax",
        through="FkDocumentLineTax",
        related_name="financial_document_lines",
        description="Taxes",
    )
    subtotal = Monetary(description="Subtotal", calculate="compute_subtotal", store=True, currency_field="currency")
    total = Monetary(description="Subtotal", calculate="compute_line_total", store=True, currency_field="currency")
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="financial_document_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    currency = ManyToOne(
        "Currency",
        related_name="financial_document_lines",
        description="Currency",
        store=False,
        related_field="financial_document__currency",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="financial_document_lines",
        description="Company",
        related_field="financial_document__company",
        on_delete="CASCADE",
    )

    # === Report Related Fields (stored for pivot/reporting) ===
    doc_contact = ManyToOne(
        "Contact",
        related_name="financial_document_lines_contact",
        description="Contact",
        related_field="financial_document__contact",
        on_delete="SET NULL",
    )
    doc_date = Date(
        description="Invoice Date",
        related_field="financial_document__date",
    )
    doc_state = Selection(
        choices=["Draft", "Posted", "Cancelled"],
        description="Document Status",
        related_field="financial_document__state",
    )
    doc_type = Selection(
        choices=["Customer Invoice", "Vendor Bill", "Credit Note", "Debit Note"],
        description="Document Type",
        related_field="financial_document__type",
    )
    doc_payment_status = Selection(
        choices=["Unpaid", "Partially Paid", "Paid"],
        description="Payment Status",
        related_field="financial_document__payment_status",
    )
    doc_user = ManyToOne(
        "User",
        related_name="financial_document_lines_user",
        description="Salesperson",
        related_field="financial_document__user",
        on_delete="SET NULL",
    )
    doc_journal = ManyToOne(
        "Journal",
        related_name="financial_document_lines_journal",
        description="Journal",
        related_field="financial_document__journal",
        on_delete="SET NULL",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="financial_document_lines_category",
        description="Product Category",
        related_field="product__product__category",
        on_delete="SET NULL",
    )

    @Model.calculate("quantity", "unit_price", "taxes")
    async def compute_subtotal(self):
        for record in self:
            if record.display_type != "Product":
                record.subtotal = 0.0
                continue
            subtotal = record.quantity * record.unit_price * (1 - record.discount / 100)
            record.subtotal = subtotal

    async def _get_default_account(cls, doc_type, company):
        """Get the default income/expense account based on document type."""
        env = env_ctx.get()
        CompanyConfig = get_model("CompanyConfig")
        company_id = company.id
        if not company_id:
            return None

        if doc_type in ["Customer Invoice", "Credit Note"]:
            account_id = await CompanyConfig.get_value("default_income_account", company_id)
        elif doc_type in ["Vendor Bill", "Debit Note"]:
            account_id = await CompanyConfig.get_value("default_expense_account", company_id)
        else:
            return None

        if account_id:
            Account = get_model("Account")
            return await Account.filter(id=account_id).first()
        return None

    @Model.ui_effect("product")
    async def update_from_product(self):
        """
        When product (variant) is selected, populate description, price, and account
        from the variant and its parent product template's category.
        """
        await self.fetch_related("product", "financial_document")
        if self.product:
            self.description = self.product.display_name

            # Get the parent product template for pricing, UoM, and category
            await self.product.fetch_related("product")
            product_template = self.product.product

            # Set UoM from product template
            if product_template:
                await product_template.fetch_related("uom")
                if product_template.uom:
                    self.uom = product_template.uom

            # Set unit price based on document type
            # ProductVariant has get_sale_price() and get_cost_price() methods
            # that include the variant's extra price on top of base price
            record_type = None
            if self.financial_document:
                record_type = self.financial_document.type
                await self.financial_document.fetch_related("currency", "company", "company__currency")

            if record_type in ["Customer Invoice", "Credit Note"]:
                price = await self.product.get_sale_price()
            elif record_type in ["Vendor Bill", "Debit Note"]:
                price = await self.product.get_cost_price()
            else:
                # Fallback to sale price if no document type
                price = await self.product.get_sale_price()

            # Convert price from company base currency to document currency
            if self.financial_document and self.financial_document.company and self.financial_document.currency:
                CurrencyRate = get_model("CurrencyRate")
                company_currency = self.financial_document.company.currency
                doc_currency = self.financial_document.currency
                price = await CurrencyRate.convert(
                    price,
                    company_currency.id,
                    doc_currency.id,
                    self.financial_document.company.id,
                    self.financial_document.date,
                )

            self.unit_price = price

            # Fetch product template's category and its accounts
            account = None
            if product_template:
                await product_template.fetch_related("category")
                if product_template.category:
                    category = product_template.category

                    if record_type in ["Customer Invoice", "Credit Note"]:
                        account = category.income_account
                    elif record_type in ["Vendor Bill", "Debit Note"]:
                        account = category.expense_account

            # Fallback to company defaults if category doesn't have account set
            if not account and self.financial_document and self.financial_document.company:
                account = await self._get_default_account(record_type, self.financial_document.company)

            if account:
                self.account = account

    @Model.ui_effect("uom")
    async def on_uom_change(self):
        """Convert unit price when UoM changes."""
        if not self.product or not self.uom:
            return

        await self.fetch_related("uom", "product", "financial_document")
        await self.product.fetch_related("product")
        product_template = self.product.product
        if not product_template:
            return
        await product_template.fetch_related("uom")
        product_uom = product_template.uom
        if not product_uom:
            return

        # Get base price per product's UoM
        record_type = None
        if self.financial_document:
            record_type = self.financial_document.type
        if record_type in ["Customer Invoice", "Credit Note"]:
            price = await self.product.get_sale_price()
        elif record_type in ["Vendor Bill", "Debit Note"]:
            price = await self.product.get_cost_price()
        else:
            price = await self.product.get_sale_price()

        # Convert price from product's base UoM to line UoM
        if self.uom.id != product_uom.id:
            product_factor = product_uom.factor or 1.0
            line_factor = self.uom.factor or 1.0
            price = price * (line_factor / product_factor)

        self.unit_price = price

    @Model.calculate("quantity", "unit_price", "taxes")
    async def compute_line_total(self):
        for record in self:
            if record.display_type != "Product":
                record.total = 0.0
                continue
            subtotal = record.quantity * record.unit_price * (1 - record.discount / 100)
            await record.fetch_related("taxes", "financial_document")
            # Apply the document's tax rule so the line tax
            # reflects customer-location-based mapping, consistent with the
            # document totals.
            taxes = record.taxes
            if record.financial_document:
                taxes = await record.financial_document._tax_rule_mapped_taxes(record.taxes)
            tax_result = await get_model("Tax").compute_tax(taxes, subtotal, False, totals_only=True)
            total_tax = tax_result["total"]
            record.total = subtotal + total_tax

    @Model.validate("uom", "product")
    async def validate_uom_category(self):
        """Ensure selected UoM is compatible with product's UoM (same category)."""
        if not self.uom or not self.product:
            return
        await self.fetch_related("uom", "product")
        await self.product.fetch_related("product")
        product_template = self.product.product
        if not product_template:
            return
        await product_template.fetch_related("uom")
        product_uom = product_template.uom
        if not product_uom:
            return
        if not await self.uom.is_compatible(product_uom):
            await self.uom.fetch_related("category")
            await product_uom.fetch_related("category")
            uom_cat = self.uom.category.name if self.uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                f"UoM '{self.uom.name}' ({uom_cat}) is not compatible with "
                f"product UoM '{product_uom.name}' ({product_cat}). "
                "Please select a UoM from the same category."
            )


class FkDocumentLineTax(Model):
    financial_document_line = ManyToOne(
        "FinancialDocumentLine", related_name="financial_document_line_taxes", on_delete="CASCADE"
    )
    tax = ManyToOne("Tax", related_name="tax_financial_document_lines", on_delete="CASCADE")
