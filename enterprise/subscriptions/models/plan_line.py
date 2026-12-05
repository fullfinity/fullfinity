# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FkPlanLineTax(Model):
    """Junction table for plan line taxes."""

    _verbose_name = "Plan Line Tax"

    line = ManyToOne("PlanLine", related_name="line_taxes", on_delete="CASCADE")
    tax = ManyToOne("Tax", related_name="plan_line_taxes", on_delete="CASCADE")


class PlanLine(Model):
    """A line on a plan — one product/quantity/price that the plan includes.

    This is the template a subscription snapshots when it's instantiated from
    the plan. Shape mirrors SubscriptionLine so the copy is 1:1."""

    _verbose_name = "Plan Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]

    plan = ManyToOne(
        "RecurringPlan",
        related_name="lines",
        required=True,
        description="Plan",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")

    product = ManyToOne(
        "ProductVariant",
        related_name="plan_lines",
        description="Product",
        on_delete="SET NULL",
        # A subscription bills the customer, so its lines carry sellable products.
        filter="Q(sale_allowed=True)",
    )
    # What picking a product decides — text, unit, price, income account, taxes — derived
    # on every way a plan is built (editable computes, see `compute_from_product`), kept
    # once somebody gives it, derived again when the product changes.
    description = Text(
        description="Description",
        required=True,
        calculate="compute_description",
        store=True,
        readonly=False,
    )
    charge_type = Selection(
        choices=["Recurring", "One-Time"],
        default="Recurring",
        description="Charge Type",
        hint="Recurring bills every period; One-Time bills once when the subscription starts (e.g. a setup fee)",
    )
    quantity = Float(description="Quantity", default=1.0, precision="uom__rounding", suffix_field="uom")
    uom = ManyToOne(
        "UoM",
        related_name="plan_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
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
    discount = Float(description="Discount", default=0.0)
    per_unit = Boolean(
        default=False,
        description="Per Unit",
        hint="Its quantity is the subscription's quantity: the number of users, licences or units it is sold by. Changing the quantity, here or on a plan change, sets every line priced per unit and leaves fixed fees as they are.",
    )
    account = ManyToOne(
        "Account",
        related_name="plan_lines",
        description="Income Account",
        on_delete="RESTRICT",
        filter="Q(type__in=['Income', 'Other Income'])",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    taxes = ManyToMany(
        "Tax",
        through="FkPlanLineTax",
        through_fields=("line", "tax"),
        related_name="plan_lines",
        description="Taxes",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_subtotal",
        store=True,
        currency_field="currency",
    )

    currency = ManyToOne(
        "Currency",
        related_name="plan_lines",
        description="Currency",
        store=False,
        related_field="plan__currency",
        on_delete="SET NULL",
    )

    @Model.calculate("quantity", "unit_price", "discount", "taxes", "currency")
    async def compute_subtotal(self):
        """The line's NET — what MRR and the recurring total count, and exactly the net
        of the invoice line it bills as (Tax.compute_line)."""
        Tax = get_model("Tax")
        for record in self:
            amounts = await Tax.compute_line(
                record.taxes, record.quantity, record.unit_price, record.discount,
                currency=record.currency,
            )
            record.subtotal = amounts["subtotal"]

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # The same answers a subscription line and an invoice line give
    # (Account.product_line_accounts, FinancialDocumentLine.product_unit_price), so a plan
    # line and the subscription line it seeds price and book identically.

    @Model.calculate("product")
    async def compute_from_product(self):
        """The unit, income account and taxes the product gives the line.

        A plan belongs to no company, so the account is the product category's as the
        reader's company reads it, with no company default to fall back on — a subscription
        line resolves its own company's when it is billed. The taxes are the product's sale
        taxes as they stand: a plan is a template, and each subscription charges them
        through its own customer's rule (Subscription._build_plan_line_commands).
        """
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product", "product__product", "product__product__uom", "product__product__sale_taxes",
        )
        accounts = await get_model("Account").product_line_accounts([
            (line.product.product, "Sale", None) if line.product and line.product.product else None
            for line in lines
        ])
        TaxRule = get_model("TaxRule")
        for line, account in zip(lines, accounts):
            template = line.product.product if line.product else None
            if template is None:
                line.uom = None
                line.account = None
                line.taxes = []
                continue
            line.uom = template.uom
            line.account = account
            line.taxes = await TaxRule.applied_taxes(template.sale_taxes, None, product=template)

    @Model.calculate("product")
    async def compute_description(self):
        await self.fetch_related("product")
        for line in self:
            # A line with no product says what was typed.
            line.description = line.product.display_name if line.product else line.description

    @Model.calculate("product", "plan")
    async def compute_unit_price(self):
        """The product's price for the PLAN's billing period (`SubscriptionPrice`), else its
        list price, in the plan's currency — a plan priced in one currency may list products
        priced in another."""
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product", "product__product", "product__product__uom", "product__product__currency",
            "product__attribute_values", "plan", "plan__currency",
        )
        DocumentLine = get_model("FinancialDocumentLine")
        Price = get_model("SubscriptionPrice")
        for line in lines:
            if not line.product or not line.product.product:
                line.unit_price = line.unit_price if line.unit_price is not None else 0.0
                continue
            plan = line.plan
            if plan is not None and line.charge_type == "Recurring":
                # The product's price for the plan's billing period, where it has one.
                price = await Price.price_for(line.product, plan.interval_count, plan.interval_unit,
                                              plan.currency)
                if price is not None:
                    line.unit_price = price
                    continue
            line.unit_price = await DocumentLine.product_unit_price(
                line.product.product,
                "Sale",
                variant=line.product,
                currency=line.plan.currency if line.plan else None,
            )

    @Model.ui_effect("product")
    async def update_from_product(self):
        """Clearing the product clears its derivation — a plan line that keeps the old
        product's price and income account seeds every subscription it starts with it.
        (Picking one derives the line through its computes, on every path.)"""
        if self.product:
            return
        self.description = ""
        self.uom = None
        self.unit_price = 0.0
        self.account = None
        self.taxes = []
