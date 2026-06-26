from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class CommissionPlan(Model):
    """Commission plans for salespeople, calculated on invoices."""

    _verbose_name = "Commission Plan"

    # === Basic Info ===
    name = Char(
        max_length=255,
        required=True,
        description="Plan Name",
    )
    active = Boolean(
        default=True,
        description="Active",
    )

    # === Commission Rules ===
    rules = OneToMany(
        "CommissionRule",
        related_name="plan",
        description="Commission Rules",
    )

    # === Assigned Users ===
    users = ManyToMany(
        "User",
        related_name="commission_plans",
        through="FkCommissionPlanUser",
        description="Salespeople",
        hint="Users this plan applies to",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="commission_plans",
        on_delete="CASCADE",
        description="Company",
    )

    # === Commission Trigger ===
    trigger_on = Selection(
        choices=["Invoice Posted", "Invoice Paid"],
        default="Invoice Posted",
        description="Calculate Commission",
        hint="When to calculate and create commission records",
    )

    # =========================================================================
    # METHODS
    # =========================================================================

    async def calculate_commission_for_invoice(self, invoice):
        """Calculate commission for an invoice.

        Args:
            invoice: FinancialDocument (invoice) instance

        Returns:
            float: Total commission amount
        """
        await self.fetch_related("rules", "rules__product_categories")

        total_commission = 0.0
        await invoice.fetch_related("lines", "lines__product_variant", "lines__product_variant__category")

        for line in invoice.lines or []:
            # Find applicable rule
            rule = await self._find_applicable_rule_for_invoice_line(line)
            if rule:
                commission = await rule._calculate_invoice_line_commission(line, invoice)
                total_commission += commission

        return total_commission

    async def _find_applicable_rule_for_invoice_line(self, line):
        """Find the most specific applicable rule for an invoice line.

        Args:
            line: FinancialDocumentLine instance

        Returns:
            CommissionRule or None
        """
        await self.fetch_related("rules", "rules__product_categories", "rules__products")
        rules = self.rules or []

        # Sort by specificity: product > category > all
        product_rules = []
        category_rules = []
        general_rules = []

        for rule in rules:
            if not rule.active:
                continue

            if rule.products:
                product_rules.append(rule)
            elif rule.product_categories:
                category_rules.append(rule)
            else:
                general_rules.append(rule)

        # Check product-specific rules first
        if line.product_variant:
            for rule in product_rules:
                product_ids = [p.id for p in (rule.products or [])]
                if line.product_variant.id in product_ids:
                    return rule

            # Check category rules
            await line.fetch_related("product_variant__category")
            if line.product_variant and line.product_variant.category:
                for rule in category_rules:
                    category_ids = [c.id for c in (rule.product_categories or [])]
                    if line.product_variant.category.id in category_ids:
                        return rule

        # Return first general rule
        return general_rules[0] if general_rules else None


class CommissionRule(Model):
    """Individual commission rule within a plan."""

    _verbose_name = "Commission Rule"

    # === Parent Link ===
    plan = ManyToOne(
        "CommissionPlan",
        related_name="rules",
        on_delete="CASCADE",
        required=True,
        description="Commission Plan",
    )

    # === Basic Info ===
    name = Char(
        max_length=255,
        required=True,
        description="Rule Name",
    )
    active = Boolean(
        default=True,
        description="Active",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Commission Type ===
    commission_type = Selection(
        choices=["Percentage", "Fixed", "Fixed Per Unit", "Margin Percentage"],
        default="Percentage",
        required=True,
        description="Commission Type",
    )

    # === Commission Rate ===
    rate = Float(
        default=0.0,
        required=True,
        description="Rate",
        hint="Percentage or fixed amount based on commission type",
    )

    # === Based On ===
    based_on = Selection(
        choices=["Total", "Subtotal", "Line Subtotal", "Margin"],
        default="Subtotal",
        description="Based On",
        hint="What amount the percentage is calculated from",
    )

    # === Product Restrictions ===
    product_categories = ManyToMany(
        "ProductCategory",
        related_name="commission_rules",
        through="FkCommissionRuleCategory",
        description="Product Categories",
        hint="Limit to specific categories (empty = all)",
    )
    products = ManyToMany(
        "ProductVariant",
        related_name="commission_rules",
        through="FkCommissionRuleProduct",
        description="Products",
        hint="Limit to specific products (empty = all)",
    )

    # === Thresholds ===
    min_amount = Float(
        default=0.0,
        description="Minimum Amount",
        hint="Minimum invoice amount for this rule to apply",
    )
    max_amount = Float(
        description="Maximum Amount",
        hint="Maximum invoice amount (empty = unlimited)",
    )

    # =========================================================================
    # METHODS
    # =========================================================================

    async def _calculate_invoice_line_commission(self, line, invoice):
        """Calculate commission for a single invoice line.

        Args:
            line: FinancialDocumentLine instance
            invoice: FinancialDocument instance

        Returns:
            float: Commission amount
        """
        # Determine base amount
        if self.based_on == "Total":
            base = invoice.total_amount
        elif self.based_on == "Subtotal":
            base = invoice.subtotal
        elif self.based_on == "Line Subtotal":
            base = line.subtotal
        elif self.based_on == "Margin":
            # Calculate margin (subtotal minus cost of goods). ProductVariant
            # exposes cost via get_cost_price() (template cost + variant extra),
            # not a `cost` field.
            cost = 0.0
            if line.product_variant:
                unit_cost = await line.product_variant.get_cost_price()
                cost = (unit_cost or 0) * line.quantity
            base = line.subtotal - cost
        else:
            base = line.subtotal

        # Check thresholds
        if self.min_amount and base < self.min_amount:
            return 0.0
        if self.max_amount and base > self.max_amount:
            base = self.max_amount

        # Calculate commission
        if self.commission_type == "Percentage":
            return base * (self.rate / 100)
        elif self.commission_type == "Fixed":
            return self.rate
        elif self.commission_type == "Fixed Per Unit":
            return self.rate * line.quantity
        elif self.commission_type == "Margin Percentage":
            return base * (self.rate / 100)

        return 0.0


class Commission(Model):
    """Recorded commission for an invoice."""

    _verbose_name = "Commission"

    # === Invoice Link (Primary - commission is earned on invoice) ===
    invoice = ManyToOne(
        "FinancialDocument",
        related_name="commissions",
        on_delete="CASCADE",
        required=True,
        description="Invoice",
        hint="The invoice that triggered this commission",
    )

    # === Commission Info ===
    user = ManyToOne(
        "User",
        related_name="commissions",
        on_delete="SET NULL",
        description="Salesperson",
    )
    plan = ManyToOne(
        "CommissionPlan",
        related_name="commissions",
        on_delete="SET NULL",
        description="Commission Plan",
    )

    # === Amounts ===
    base_amount = Float(
        default=0.0,
        description="Base Amount",
        hint="Invoice amount used for calculation",
    )
    commission_amount = Float(
        default=0.0,
        description="Commission Amount",
    )
    rate = Float(
        default=0.0,
        description="Rate Applied",
    )

    # === Status ===
    state = Selection(
        choices=["Draft", "Confirmed", "Paid", "Cancelled"],
        default="Draft",
        description="Status",
    )

    # === Dates ===
    invoice_date = Date(
        description="Invoice Date",
        calculate="compute_invoice_date",
        store=True,
    )
    payment_date = Date(
        description="Payment Date",
    )
    payment_reference = Char(
        max_length=255,
        description="Payment Reference",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="commissions",
        on_delete="CASCADE",
        description="Company",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("invoice")
    async def compute_invoice_date(self):
        """Get invoice date from linked invoice."""
        if self.invoice:
            await self.fetch_related("invoice")
            self.invoice_date = self.invoice.date if self.invoice else None
        else:
            self.invoice_date = None

    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_confirm(cls, records):
        """Confirm the commission."""
        await cls.update(records, state="Confirmed")

    @Model.method
    async def action_mark_paid(cls, records):
        """Mark commission as paid."""
        from datetime import date

        await cls.update(records, state="Paid", payment_date=date.today())

    @Model.method
    async def action_cancel(cls, records):
        """Cancel the commission."""
        await cls.update(records, state="Cancelled")


# === Junction Tables ===


class FkCommissionPlanUser(Model):
    """Junction table for commission plan users."""

    _verbose_name = "Commission Plan User"

    commission_plan = ManyToOne(
        "CommissionPlan",
        on_delete="CASCADE",
        required=True,
        related_name="plan_user_links",
    )
    user = ManyToOne(
        "User",
        on_delete="CASCADE",
        required=True,
        related_name="commission_plan_user_links",
    )


class FkCommissionRuleCategory(Model):
    """Junction table for commission rule categories."""

    _verbose_name = "Commission Rule Category"

    commission_rule = ManyToOne(
        "CommissionRule",
        on_delete="CASCADE",
        required=True,
        related_name="rule_category_links",
    )
    product_category = ManyToOne(
        "ProductCategory",
        on_delete="CASCADE",
        required=True,
        related_name="commission_rule_category_links",
    )


class FkCommissionRuleProduct(Model):
    """Junction table for commission rule products."""

    _verbose_name = "Commission Rule Product"

    commission_rule = ManyToOne(
        "CommissionRule",
        on_delete="CASCADE",
        required=True,
        related_name="rule_product_links",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        on_delete="CASCADE",
        required=True,
        related_name="commission_rule_product_links",
    )
