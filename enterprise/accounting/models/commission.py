# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import round_float


# Bases measured on the whole invoice — a rule on one of these pays once per invoice.
_INVOICE_LEVEL_BASES = ("Total", "Subtotal")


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
        clone=True,
    )

    # === Assigned Users ===
    users = ManyToMany(
        "User",
        related_name="commission_plans",
        through="FkCommissionPlanUser",
        description="Salespeople",
        hint="Users this plan applies to",
        filter="Q(groups__identifier='core_internal')",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="commission_plans",
        on_delete="CASCADE",
        description="Company",
    )
    # The currency the rules' thresholds are written in: the plan's company's, or — a plan
    # shared by the group — the currency of the company reading it.
    currency = ManyToOne(
        "Currency",
        related_name="commission_plans_currency",
        description="Currency",
        calculate="compute_currency",
        store=False,
        on_delete="SET NULL",
    )

    # === Commission Trigger ===
    trigger_on = Selection(
        choices=["Invoice Posted", "Invoice Paid"],
        default="Invoice Posted",
        description="Calculate Commission",
        hint="When to calculate and create commission records",
    )

    @Model.calculate("company")
    async def compute_currency(self):
        await assign_company_currency(self)

    # =========================================================================
    # METHODS
    # =========================================================================

    async def calculate_commission_for_invoice(self, invoice):
        """The commission this plan pays on `invoice`, in the invoice's COMPANY currency.

        A commission is the company's to pay its salesperson, in the money the company pays
        in, and the plan's thresholds and fixed rates are written in that currency too (a
        plan belongs to the invoice's company, or is shared and read in it). So the
        invoice's figures cross over once, here, at the invoice's own exchange rate — the
        rate its journal entry was booked at — and every comparison and every amount after
        that is in one currency. A $1,000 minimum is $1,000 of a euro invoice, not €1,000,
        and a $50 fixed commission is $50.

        Args:
            invoice: FinancialDocument (invoice) instance

        Returns:
            float: Total commission amount, in the invoice's company currency
        """
        await self.fetch_related("rules", "rules__product_categories")

        total_commission = 0.0
        # The line's variant field is `product`, not `product_variant` — that name belongs to
        # CommissionRuleProduct below. Reading it off a line raised AttributeError on every
        # invoice, and `_sync_commissions` logs and swallows, so sales commission produced
        # nothing at all and said nothing about it.
        await invoice.fetch_related(
            "lines", "lines__product", "lines__product__category", "company", "company__currency"
        )
        # Invoice currency → company currency: 1 unit of the invoice's = `rate` of the company's.
        rate = invoice.exchange_rate or 1.0

        # Each line is matched to its most specific rule. A rule based on the line's own
        # amount pays per line; one based on the INVOICE's subtotal or total pays once for
        # the invoice, however many of its lines it matched — paying it per line multiplied
        # the commission by the number of lines.
        per_invoice = {}  # rule id -> (rule, [lines])
        for line in invoice.lines or []:
            if line.display_type != "Product":
                continue
            rule = await self._find_applicable_rule_for_invoice_line(line)
            if not rule:
                continue
            if rule.based_on in _INVOICE_LEVEL_BASES:
                per_invoice.setdefault(rule.id, (rule, []))[1].append(line)
            else:
                total_commission += await rule._calculate_invoice_line_commission(line, invoice, rate)
        for rule, lines in per_invoice.values():
            total_commission += await rule._calculate_invoice_commission(invoice, lines, rate)

        currency = invoice.company.currency if invoice.company else None
        rounding = (currency.rounding if currency else None) or 0.01
        return round_float(total_commission, rounding=rounding)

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

        # Fetch before the reads below: `line.product.id` dereferences the relation, which
        # raises when it was never loaded. The fetch further down (for the category hop) was
        # too late to help the product-rule match above it.
        await line.fetch_related("product")

        # Check product-specific rules first
        if line.product:
            for rule in product_rules:
                product_ids = [p.id for p in (rule.products or [])]
                if line.product.id in product_ids:
                    return rule

            # Check category rules
            await line.fetch_related("product__category")
            if line.product and line.product.category:
                for rule in category_rules:
                    category_ids = [c.id for c in (rule.product_categories or [])]
                    if line.product.category.id in category_ids:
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
        hint="Percentage, or a fixed amount in the plan's currency, depending on the commission type",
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
    min_amount = Monetary(
        default=0.0,
        description="Minimum Amount",
        currency_field="currency",
        hint="Minimum invoice amount for this rule to apply. An invoice in another currency is compared at its equivalent.",
    )
    max_amount = Monetary(
        nullable=True,
        description="Maximum Amount",
        currency_field="currency",
        hint="Maximum invoice amount (empty = unlimited)",
    )
    currency = ManyToOne(
        "Currency",
        related_name="commission_rules_currency",
        description="Currency",
        related_field="plan__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # METHODS
    # =========================================================================

    async def _calculate_invoice_commission(self, invoice, lines, rate):
        """Commission for a rule based on the whole invoice (its subtotal or total), paid
        once for the invoice; `lines` are the invoice lines this rule matched (a per-unit
        rate pays on their quantity). `rate` puts the invoice's money in the company's
        currency, the one this rule's amounts and the answer are in."""
        base = (invoice.total_amount if self.based_on == "Total" else invoice.subtotal) * rate
        if self.min_amount and base < self.min_amount:
            return 0.0
        if self.max_amount and base > self.max_amount:
            base = self.max_amount
        if self.commission_type in ("Percentage", "Margin Percentage"):
            return base * (self.rate / 100)
        if self.commission_type == "Fixed":
            return self.rate
        if self.commission_type == "Fixed Per Unit":
            return self.rate * sum(line.quantity for line in lines)
        return 0.0

    async def _calculate_invoice_line_commission(self, line, invoice, rate):
        """Calculate commission for a single invoice line.

        Args:
            line: FinancialDocumentLine instance
            invoice: FinancialDocument instance
            rate: Invoice currency → company currency (`FinancialDocument.exchange_rate`).

        Returns:
            float: Commission amount, in the company's currency
        """
        # Determine base amount
        if self.based_on == "Total":
            base = invoice.total_amount
        elif self.based_on == "Subtotal":
            base = invoice.subtotal
        elif self.based_on == "Line Subtotal":
            base = line.subtotal
        elif self.based_on == "Margin":
            # The line's own margin — subtotal less its stored unit cost × quantity. That cost
            # is the order line's when the invoice was raised from a sale, and the recognised
            # cost of goods sold under perpetual inventory, so the commission is paid on the
            # margin the invoice, the order and the books report — not on the product's cost
            # on whatever day the commission happens to be worked out.
            base = line.margin
        else:
            base = line.subtotal
        # The invoice's money in the company's currency — the one the thresholds below are
        # written in and the commission is paid in.
        base *= rate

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
    """A salesperson commission, earned on a customer invoice.

    Every commission is generated automatically from a posted/paid invoice by
    the commission engine (see FinancialDocumentCommission) — they are never
    hand-created. A manager can correct the payable amount with the "Adjust
    Commission" wizard, which records a signed ``adjustment`` (positive to top
    up, negative to claw back) over the computed ``commission_amount`` without
    destroying it; ``net_amount`` is what actually gets paid.
    """

    _verbose_name = "Commission"

    # Freeze a paid/cancelled commission; only the state field stays editable so
    # action_cancel (non-elevated) can still cancel a paid record. There is no
    # payment/entry relation to write back — payment_date is only set during the
    # Confirmed→Paid transition (record not yet frozen), so it needs no exclusion.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Paid', 'Cancelled'])",
    }]

    async def get_display_name(self):
        # A commission has no name of its own — identify it by salesperson and invoice.
        for record in self:
            await record.fetch_related("user", "invoice")
            parts = []
            if record.user:
                parts.append(record.user.name)
            if record.invoice:
                parts.append(record.invoice.number)
            record.display_name = " - ".join(p for p in parts if p) or str(record.id)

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
        # Staff only. A portal or public account is a login issued to a customer, not a
        # person work can be assigned to — on any database where the portal is in use,
        # leaving this unscoped fills the picker with customers.
        # Implied groups are materialized into the user-group junction, so a direct group
        # filter also matches an admin who only holds core_admin.
        filter="Q(groups__identifier='core_internal')",
        searchable=True,
    )
    plan = ManyToOne(
        "CommissionPlan",
        related_name="commissions",
        on_delete="SET NULL",
        description="Commission Plan",
    )
    # Earned on the invoice, paid in its company's currency: every amount below is the
    # invoice's converted at its own exchange rate (`calculate_commission_for_invoice`), so a
    # salesperson's commissions add up in one currency whatever their customers paid in.
    currency = ManyToOne(
        "Currency",
        related_name="commissions_currency",
        description="Currency",
        related_field="company__currency",
        store=False,
        on_delete="SET NULL",
    )

    # === Amounts ===
    base_amount = Monetary(
        currency_field="currency",
        default=0.0,
        description="Base Amount",
        hint="The invoice's total, in the company's currency.",
    )
    commission_amount = Monetary(
        currency_field="currency",
        default=0.0,
        description="Commission Amount",
        hint="The amount the commission plan computed from the invoice.",
    )
    rate = Float(
        default=0.0,
        description="Rate Applied",
        hint="The commission as a percentage of the base amount.",
    )

    # === Manual Correction (set via the Adjust Commission wizard) ===
    adjustment = Monetary(
        currency_field="currency",
        default=0.0,
        description="Adjustment",
        hint="Signed correction to the computed commission — positive to top up, negative to claw back.",
    )
    adjustment_reason = Char(
        max_length=255,
        description="Adjustment Reason",
        hint="Why the payable amount was corrected.",
    )
    net_amount = Monetary(
        currency_field="currency",
        default=0.0,
        calculate="compute_net_amount",
        store=True,
        description="Net Payable",
        hint="Computed commission plus any manual adjustment — the amount actually paid.",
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
        searchable=True,
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="commissions",
        on_delete="CASCADE",
        description="Company",
        # Earned on a posted invoice, created by the posting engine — derive the
        # company from the invoice so it's always scoped without a creation-code change.
        related_field="invoice__company",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("invoice")
    async def compute_invoice_date(self):
        """Get invoice date from linked invoice."""
        for record in self:
            record.invoice_date = record.invoice.date if record.invoice else None

    @Model.calculate("commission_amount", "adjustment")
    async def compute_net_amount(self):
        """Payable = computed commission + manual correction (signed)."""
        for record in self:
            record.net_amount = record.commission_amount + record.adjustment

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_adjust_commission(self):
        """Open the Adjust Commission wizard to correct the payable amount."""
        return {
            "type": "wizard",
            "model": "AdjustCommissionWizard",
            "title": t("Adjust Commission"),
            "ctx": {"active_id": self.id},
        }

    @Model.method
    async def action_confirm(cls, records):
        """Confirm the commission."""
        await cls.update(records, state="Confirmed")

    @Model.method
    async def action_mark_paid(cls, records):
        """Mark commission as paid."""
        # Paid on the day of each commission's own company (the invoice's) — a selection can span
        # companies, so group by it rather than stamp one day on all.
        by_day = {}
        for record in records:
            by_day.setdefault(await company_today(record.company_id), []).append(record)
        for day, group in by_day.items():
            await cls.update(group, state="Paid", payment_date=day)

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
