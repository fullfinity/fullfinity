# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.logging import setup_logger
from fullfinity.engine.utils import round_float

from ._adjustments import INVOICE_ALLOWANCES, INVOICE_CHARGES

logger = setup_logger()


class FinancialDocumentLine(Model):
    _verbose_name = "Invoice Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]
    # A posted document's lines are what it charged — the journal entry was built from
    # them. Changing one after posting left a document showing one total while the books
    # held another (and its "amount paid" made up the difference). Frozen while the
    # document is Posted or Cancelled; adding or removing a line is refused by
    # `create`/`delete`, which the update freeze does not cover.
    _controlled_edits = [{"rows": True, "exclusions": [], "condition": "Q(doc_state__in=['Posted', 'Cancelled'])"}]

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
        # What the document's side may trade in: a customer invoice or credit note offers
        # sellable products, a bill or debit note purchasable ones. A Q-expression cannot
        # branch, so each half is written as "must be True, unless this is not the side
        # that cares": on a sale document `sale_allowed__in=[True, True]` admits only
        # sellable products; on a purchase document it is `[True, False]`, which admits all.
        # The flags are the parent's own (FinancialDocument.compute_document_side).
        filter=(
            "Q(sale_allowed__in=[True, _parent.is_sale_document]) & "
            "Q(purchase_allowed__in=[True, _parent.is_purchase_document])"
        ),
    )
    # What picking a product decides — the text, unit, account, taxes and price — is the
    # LINE's rule, so each is an editable stored compute (see "DERIVED FROM THE PRODUCT"
    # below): derived on every path a line is raised by (the form, an import, the API, an
    # assistant), kept once somebody gives it, derived again when the product changes.
    description = Text(
        description="Description",
        required=True,
        calculate="compute_description",
        store=True,
        readonly=False,
    )
    quantity = Float(
        description="Quantity",
        default=1.0,
        precision="uom__rounding",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="financial_document_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    unit_price = Monetary(
        description="Unit Price",
        currency_field="currency",
        calculate="compute_unit_price",
        store=True,
        readonly=False,
    )
    discount = Float(
        description="Discount",
        default=0.0,
    )
    # A line that is not an item sold but a discount or charge on the invoice AS A WHOLE —
    # a loyalty discount, the freight. Its amount, account and taxes are an ordinary line's,
    # so the totals, the tax and the journal entry treat it like any other line (a discount
    # across several VAT rates is one line per rate, as tax is charged on what is paid).
    # What changes is how the invoice STATES it: an e-invoice carries it as a document-level
    # allowance (EN 16931 BG-20) or charge (BG-21) under its own VAT category, not as an
    # item. Blank on an ordinary line.
    adjustment = Selection(
        choices=INVOICE_ALLOWANCES + INVOICE_CHARGES,
        description="Invoice-Wide Adjustment",
        hint="Set when this line is a discount or charge on the whole invoice rather than an "
        "item — e-invoices state it as such. A discount is entered as a negative amount, a "
        "charge as a positive one.",
    )
    # The percentage a discount or charge was given as (Add Discount), stated beside its
    # amount on an e-invoice (BT-94/BT-101). Blank is a fact — an amount given as an amount.
    adjustment_percent = Float(
        nullable=True,
        description="Adjustment %",
        hint="The percentage of the invoice's items this discount or charge was given as.",
    )
    # The line of the posted document this one reverses — set on every line of a credit or
    # debit note made by reversing an invoice or bill (`action_create_reversal`), blank on
    # anything written by hand. It is what lets a reversal undo exactly what its original
    # did: bill back the same order lines, take back the price variance a bill booked.
    reversed_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="reversal_lines",
        on_delete="SET NULL",
        clone=False,
        description="Reverses",
        hint="The line of the invoice or bill this line reverses.",
    )
    account = ManyToOne(
        "Account",
        related_name="financial_document_lines",
        description="Account",
        on_delete="RESTRICT",
        filter="Q(type__nin=['Receivable','Payable']) & (Q(companies__in=[_parent.company]) | Q(companies__isnull=True))",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    taxes = ManyToMany(
        "Tax",
        through="FkDocumentLineTax",
        related_name="financial_document_lines",
        description="Taxes",
        filter="Q(applies_on='Sale') | Q(applies_on='Both')",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # Both from ONE tax computation: `subtotal` is the NET (what posts to revenue/expense),
    # `total` the net plus tax. With an inclusive tax the priced amount (quantity × unit
    # price) already holds the tax, so neither is that amount.
    subtotal = Monetary(description="Subtotal", calculate="compute_line_total", store=True, currency_field="currency")
    total = Monetary(description="Total", calculate="compute_line_total", store=True, currency_field="currency")

    # === Cost & Margin (customer invoices and credit notes) ===
    # What one unit of this line cost, in the document's currency and per the line's unit —
    # the cost the margin below is reported against. Where it comes from is a question with
    # one answer per installed app, each a fragment of `compute_cost`: the product's cost on
    # the invoice date here; the order line's cost when the line was billed from an order
    # (Sales); the cost the books recognise as COGS for it under perpetual inventory (the
    # Sales/Inventory Accounting bridge, which also rewrites it when a late delivery or a
    # recost changes that figure). A credit note made by reversal is a copy, so it carries
    # the cost of the line it reverses.
    #
    # Editable while the document is a draft (an invoice raised without an order may know
    # its cost better than the catalogue does); frozen when it posts, with the document's
    # other figures. Seen and written only by the Costs & Margins group. A bill has no
    # margin, so its lines carry no cost.
    cost = Monetary(
        description="Unit Cost",
        currency_field="currency",
        calculate="compute_cost",
        store=True,
        readonly=False,
        groups=["invoicing_costs_margins"],
        hint="What one unit of this line cost you. Margin is reported from it.",
    )
    margin = Monetary(
        description="Margin",
        currency_field="currency",
        calculate="compute_margin",
        store=True,
        groups=["invoicing_costs_margins"],
        hint="Line subtotal (after discount, before tax) minus unit cost × quantity.",
    )
    margin_percent = Float(
        description="Margin %",
        default=0.0,
        calculate="compute_margin",
        store=True,
        groups=["invoicing_costs_margins"],
        hint="Margin as a percentage of the line subtotal.",
    )
    # The same cost and margin as REPORTING figures: in the company's currency, at the rate
    # the document was booked at (what its journal entry used), and negative on a credit
    # note. Summed across documents these add up — a refund subtracts, a euro invoice and a
    # dollar one land in one currency without a reporting-day rate — so Invoice Analysis
    # can set them beside the ledger. Under perpetual inventory, once goods have shipped,
    # Cost of Sales is what the books post to cost of goods sold for the line (the line's
    # `cost` is the recognised unit cost), to the cent per line.
    cost_of_sales = Monetary(
        description="Cost of Sales",
        currency_field="company_currency",
        calculate="compute_reporting_amounts",
        store=True,
        groups=["invoicing_costs_margins"],
        hint="Unit cost × quantity in your company's currency, at the document's rate. "
        "Negative on a credit note.",
    )
    gross_margin = Monetary(
        description="Gross Margin",
        currency_field="company_currency",
        calculate="compute_reporting_amounts",
        store=True,
        groups=["invoicing_costs_margins"],
        hint="Subtotal less cost of sales, in your company's currency, at the document's "
        "rate. Negative on a credit note.",
    )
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
    company_currency = ManyToOne(
        "Currency",
        related_name="financial_document_lines_company_currency",
        description="Company Currency",
        related_field="financial_document__company__currency",
        on_delete="SET NULL",
        store=False,
    )
    # The value customs assessed for this line's goods — their cost, insurance and freight to
    # the border plus the duty — as the customs declaration states it, in the company's own
    # currency (customs converts at its own rate, so a figure in the bill's currency would
    # not reproduce the declaration). Read only by a tax `levied_on_customs_value`, which is
    # levied on it instead of on the line's net. Blank is a fact: no declaration entered, and
    # such a tax then falls back to the line's net.
    customs_value = Monetary(
        nullable=True,
        currency_field="company_currency",
        description="Customs Value",
        hint="The value on the customs declaration for these goods, including freight, "
        "insurance and duty, in the company's currency. Import VAT is worked out on it.",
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

    async def create(cls, records):
        """A line can't join a document whose books are closed."""
        document_ids = {
            record.get("financial_document") if isinstance(record.get("financial_document"), int)
            else record.get("financial_document").id
            for record in records
            if record.get("financial_document")
        }
        if document_ids and await get_model("FinancialDocument").filter(
            id__in=list(document_ids), state__in=["Posted", "Cancelled"]
        ).exists():
            raise UserError(t("A line can't be added to a posted or cancelled document. Reset it to draft first."))
        return await super().create(records)

    async def delete(cls, records):
        for record in records:
            if record.doc_state == "Posted":
                raise UserError(t("A line can't be removed from a posted document. Cancel the document instead."))
        return await super().delete(records)

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # Picking a product decides what the line says, in which unit, to which account, with
    # which taxes and at what price. It used to live in the form's product effect, with a
    # partial copy (unit, taxes) in `create`: a line raised any other way — an import, the
    # API, an assistant — came out at a price of 0, posting to the company's default account
    # instead of the product category's. Each value is the caller's once given; a document
    # billed from an order passes the order line's own, and those stand.

    def _side(self) -> str:
        """Which of a product's taxes, prices and accounts this line takes: a bill or debit
        note's the purchase ones, everything else the sale ones."""
        document = self.financial_document
        return document._tax_side() if document else "Sale"

    @Model.calculate("product", "display_type", "financial_document")
    async def compute_from_product(self):
        """The unit, account and taxes the product gives the line.

        A section or note — or a product line naming no product, written as free text —
        has none of them to derive: its unit, account and taxes are whatever it was given.
        """
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product",
            "product__product",
            "product__product__uom",
            "product__product__sale_taxes",
            "product__product__purchase_taxes",
            "financial_document",
            "financial_document__tax_rule",
            "taxes",
        )
        accounts = await get_model("Account").product_line_accounts([
            (line.product.product, line._side(), line.financial_document.company_id)
            if line.display_type == "Product" and line.product and line.financial_document
            else None
            for line in lines
        ])
        TaxRule = get_model("TaxRule")
        for line, account in zip(lines, accounts):
            if line.display_type != "Product" or not line.product:
                line.uom = line.uom
                line.account = line.account
                line.taxes = list(line.taxes or [])
                continue
            template = line.product.product
            line.uom = template.uom if template else None
            line.account = account
            # The product's taxes under the document's rule — TaxRule.line_taxes, the one
            # derivation every document line makes. The line STORES the mapped result: it
            # is what the line shows, prints and posts.
            line.taxes = await TaxRule.line_taxes(
                line.product,
                line._side(),
                line.financial_document.tax_rule if line.financial_document else None,
            )

    @Model.calculate("product", "display_type")
    async def compute_description(self):
        await self.fetch_related("product")
        for line in self:
            if line.display_type != "Product" or not line.product:
                # A section, a note, or a free-text line says what was typed.
                line.description = line.description
                continue
            line.description = line.product.display_name

    @Model.calculate("product", "uom", "display_type", "financial_document")
    async def compute_unit_price(self):
        """The product's price per the line's unit, in the document's currency.

        Answers to the unit as well as the product: a dozen costs twelve of the base unit.
        A line with no product to price keeps the price it was given — a unit changed on a
        free-text line must not wipe it.
        """
        lines = list(self)
        if not lines:
            return
        # Not `uom`'s own relations: it is this page's derived value, just worked out by
        # `compute_from_product`, and read as it stands.
        await self.fetch_related(
            "product",
            "product__product",
            "product__product__uom",
            "product__product__currency",
            "product__attribute_values",
            "financial_document",
            "financial_document__currency",
            "financial_document__company",
            "financial_document__company__currency",
        )
        for line in lines:
            if line.display_type != "Product" or not line.product:
                line.unit_price = line.unit_price if line.unit_price is not None else 0.0
                continue
            document = line.financial_document
            line.unit_price = await line.product_unit_price(
                line.product.product,
                line._side(),
                variant=line.product,
                uom=line.uom,
                currency=document.currency if document else None,
                company=document.company if document else None,
                as_of_date=document.date if document else None,
            )

    async def product_unit_price(
        cls, product, side, variant=None, uom=None, currency=None, company=None, as_of_date=None
    ) -> float:
        """What one `uom` of `product` costs on a document line in `currency` — THE answer.

        Invoice and bill lines, recurring-entry lines and subscription/plan lines all ask
        this, so a product is priced the same whichever of them raised it. A sale is priced
        at the list price (the variant's, with its attribute surcharges, when `variant` is
        given), held in the PRODUCT's currency; a purchase at the cost, held in the
        COMPANY's. Converted from the product's own unit to `uom`, then into `currency` at
        `as_of_date`. Reads relations the caller is expected to have loaded for its page:
        the product's unit and currency, the company's currency, the variant's values.
        """
        if product is None:
            return 0.0
        if side == "Purchase":
            price = (await variant.get_cost_price()) if variant else product.cost_price
            source_currency = company.currency if company else None
        else:
            price = (
                (await variant.get_sale_price())
                if variant
                else await product.list_price_for_combination([])
            )
            source_currency = product.currency
        base_uom = product.uom
        if uom and base_uom and uom.id != base_uom.id:
            price = price * ((uom.factor or 1.0) / (base_uom.factor or 1.0))
        return await amount_in(
            price, source_currency, currency,
            company_id=company.id if company else None,
            as_of_date=as_of_date,
        )

    def _carries_margin(self) -> bool:
        """Whether this line is a sale of something: a product line on a customer invoice
        or credit note. A bill's cost is its price, and a section or note sells nothing."""
        document = self.financial_document
        return bool(
            self.display_type == "Product"
            and self.product
            and document
            and document.type in ("Customer Invoice", "Credit Note")
        )

    @Model.calculate("product", "uom", "display_type", "financial_document")
    async def compute_cost(self):
        """The product's cost on the invoice date, per the line's unit, in its currency.

        The answer for a line nothing more specific speaks for — an invoice raised without
        an order. Sales and the perpetual-inventory bridge re-declare this compute to answer
        first for the lines they know about; see the field.
        """
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product",
            "product__product",
            "product__product__uom",
            "financial_document",
            "financial_document__currency",
            "financial_document__company",
            "financial_document__company__currency",
        )
        for line in lines:
            if not line._carries_margin():
                line.cost = 0.0
                continue
            document = line.financial_document
            line.cost = await line.product_unit_price(
                line.product.product,
                "Purchase",
                variant=line.product,
                uom=line.uom,
                currency=document.currency,
                company=document.company,
                as_of_date=document.date,
            )

    @Model.calculate("cost", "quantity", "subtotal", "display_type", "currency")
    async def compute_margin(self):
        """Line subtotal (after its discount, before tax) minus its total cost — the rule a
        sales order line follows, so a line billed from an order shows the order's margin."""
        await self.fetch_related("currency")
        for record in self:
            if record.display_type != "Product":
                record.margin = 0.0
                record.margin_percent = 0.0
                continue
            revenue = record.subtotal
            margin = revenue - record.cost * record.quantity
            rounding = (record.currency.rounding if record.currency else None) or 0.01
            record.margin = round_float(margin, rounding=rounding)
            record.margin_percent = round(margin / revenue * 100, 2) if revenue else 0.0

    @Model.calculate(
        "cost", "quantity", "subtotal", "display_type", "doc_type",
        "financial_document", "financial_document__exchange_rate", "company_currency",
    )
    async def compute_reporting_amounts(self):
        """Cost and margin in the company's currency, signed by the document's direction."""
        await self.fetch_related("financial_document", "company_currency")
        for record in self:
            document = record.financial_document
            if (
                record.display_type != "Product"
                or not document
                or record.doc_type not in ("Customer Invoice", "Credit Note")
            ):
                record.cost_of_sales = 0.0
                record.gross_margin = 0.0
                continue
            sign = -1.0 if record.doc_type == "Credit Note" else 1.0
            rate = float(document.exchange_rate or 1.0) or 1.0
            rounding = (record.company_currency.rounding if record.company_currency else None) or 0.01
            cost = round_float(record.cost * record.quantity * rate, rounding=rounding)
            revenue = round_float(record.subtotal * rate, rounding=rounding)
            record.cost_of_sales = sign * cost
            record.gross_margin = sign * round_float(revenue - cost, rounding=rounding)

    @Model.ui_effect("product")
    async def update_from_product(self):
        """Clearing the product takes what it derived with it.

        Left behind, the line still carries the old product's description, price, unit and
        account — a bill line posting to an account nothing on it points at. (Picking a
        product derives the line through its computes, on every path.)
        """
        if self.product:
            return
        self.description = ""
        self.uom = None
        self.unit_price = 0.0
        self.account = None
        self.taxes = []

    @Model.calculate("quantity", "unit_price", "taxes", "discount", "display_type", "financial_document", "currency")
    async def compute_line_total(self):
        for record in self:
            if record.display_type != "Product":
                record.subtotal = 0.0
                record.total = 0.0
                continue
            # The stored taxes ARE the applied ones — the document's rule was applied when
            # they were derived (TaxRule.line_taxes). Mapping again here charged a chained
            # rule twice and printed taxes the line did not charge. Rounded like every
            # other line: an invoice raised from an order carries the order's figures.
            amounts = await get_model("Tax").compute_line(
                record.taxes, record.quantity, record.unit_price, record.discount,
                currency=record.currency,
            )
            record.subtotal = amounts["subtotal"]
            record.total = amounts["total"]

    @Model.validate("adjustment", "quantity", "unit_price")
    async def validate_adjustment_sign(self):
        """An invoice-wide discount lowers the invoice and a charge raises it. A positive
        "Discount" line would be stated to the customer as an allowance while it charges
        them more — so the sign is held to the kind here, where it is entered."""
        if not self.adjustment or self.display_type != "Product":
            return
        amount = self.quantity * self.unit_price
        if self.adjustment in INVOICE_ALLOWANCES and amount > 0:
            raise ValidationError(t("A discount on the whole invoice lowers it, so its amount must be negative."))
        if self.adjustment in INVOICE_CHARGES and amount < 0:
            raise ValidationError(t("A charge on the whole invoice raises it, so its amount must be positive."))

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
                t(
                    "UoM '{uom_name}' ({uom_cat}) is not compatible with "
                    "product UoM '{product_uom_name}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    uom_name=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom_name=product_uom.name,
                    product_cat=product_cat,
                )
            )


class FkDocumentLineTax(Model):
    financial_document_line = ManyToOne(
        "FinancialDocumentLine", related_name="financial_document_line_taxes", on_delete="CASCADE"
    )
    tax = ManyToOne("Tax", related_name="tax_financial_document_lines", on_delete="CASCADE")
