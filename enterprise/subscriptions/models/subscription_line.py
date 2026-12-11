# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.locale_format import readable_date
from fullfinity.engine.template_compiler import format_number
from fullfinity.engine.jinja_filters import ambient_number_locale

from .recurring_plan import DAYS_PER_MONTH


class FkSubscriptionLineTax(Model):
    """Junction table for subscription line taxes."""

    _verbose_name = "Subscription Line Tax"

    line = ManyToOne("SubscriptionLine", related_name="line_taxes", on_delete="CASCADE")
    tax = ManyToOne("Tax", related_name="subscription_line_taxes", on_delete="CASCADE")


class SubscriptionLine(Model):
    _verbose_name = "Subscription Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]

    subscription = ManyToOne(
        "Subscription",
        related_name="lines",
        required=True,
        description="Subscription",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")

    product = ManyToOne(
        "ProductVariant",
        related_name="subscription_lines",
        description="Product",
        on_delete="SET NULL",
        filter="Q(sale_allowed=True)",
    )
    # What picking a product decides — text, unit, price, income account, taxes — derived
    # on every way a subscription is raised (editable computes, see
    # `compute_from_product`), kept once somebody gives it (a plan's snapshot passes its
    # own), derived again when the product changes.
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
        hint="Recurring bills every period; One-Time bills once (setup fee, proration adjustment)",
    )
    quantity = Float(description="Quantity", default=1.0, precision="uom__rounding", suffix_field="uom")
    uom = ManyToOne(
        "UoM",
        related_name="subscription_lines",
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
        related_name="subscription_lines",
        description="Income Account",
        on_delete="RESTRICT",
        filter="Q(type__in=['Income', 'Other Income'])",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    taxes = ManyToMany(
        "Tax",
        through="FkSubscriptionLineTax",
        through_fields=("line", "tax"),
        related_name="subscription_lines",
        description="Taxes",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # This flag and the scheduled cancellation below are what running the subscription did
    # to the line. A duplicated subscription is a new agreement, so its copied lines start
    # unbilled and not cancelling — `clone=False` on all three.
    is_billed = Boolean(
        default=False,
        clone=False,
        description="Billed",
        hint="One-Time lines are marked billed once invoiced so they are not charged again",
    )
    cancel_at_period_end = Boolean(
        default=False,
        clone=False,
        description="End at Period End",
        hint="Stop billing this line from the next renewal and remove it once the period already "
        "paid for ends. The rest of the subscription carries on. Clear it before then to keep the line.",
    )
    cancel_effective_date = Date(
        description="Ends On",
        clone=False,
        hint="The paid-through date on which a line set to cancel at period end is actually removed — "
        "captured when cancellation is scheduled so it stays fixed even as the subscription renews "
        "its other lines.",
    )
    source_plan = ManyToOne(
        "RecurringPlan",
        related_name="sourced_lines",
        description="Source Plan",
        hint="The plan this line was seeded from. A plan change replaces only its own sourced lines, "
        "so independent add-on and per-server lines (blank source plan) survive a tier switch.",
        on_delete="SET NULL",
    )
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_subtotal",
        store=True,
        currency_field="currency",
    )
    mrr = Monetary(
        description="MRR",
        calculate="compute_mrr",
        store=True,
        currency_field="currency",
    )

    currency = ManyToOne(
        "Currency",
        related_name="subscription_lines",
        description="Currency",
        store=False,
        related_field="subscription__currency",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="subscription_lines",
        description="Company",
        related_field="subscription__company",
        on_delete="CASCADE",
    )

    # Whether the customer may change this line from the portal (its row's Change), as
    # `Subscription.line_change_choices` answers it.
    # Whether the line's price was set for this subscription — by its plan, or by hand — rather
    # than taken from its product's price for the billing period. A set price is kept as it is;
    # one taken from the product follows it, and a change of billing period reprices it.
    price_set = Boolean(
        default=False,
        clone=False,
        description="Price Set",
        hint="Its price was set for this subscription, by its plan or by hand, and is kept. "
        "Off, the price is the product's for the subscription's billing period, and follows it "
        "when the period changes.",
    )
    portal_changeable = Boolean(
        calculate="compute_portal_changeable",
        store=False,
        description="Customer May Change",
    )
    # A change the customer made on their own line that costs less: kept here until the period
    # they paid for ends, then made (`Subscription._apply_scheduled_line_changes`).
    scheduled_product = ManyToOne(
        "ProductVariant",
        related_name="scheduled_subscription_lines",
        on_delete="SET NULL",
        clone=False,
        description="Changes To",
        hint="The product this line changes to when the current period ends.",
    )
    scheduled_quantity = Float(
        nullable=True,
        clone=False,
        precision="scheduled_uom__rounding",
        suffix_field="scheduled_uom",
        description="Quantity From Next Period",
        hint="The quantity this line changes to when the current period ends; blank keeps it.",
    )
    # The unit the scheduled quantity is counted in: the line takes its product's unit when the
    # change is made, so it is the scheduled product's when the product changes too, else the
    # line's own. Derived, never stored — a copy could disagree with what the change will do.
    scheduled_uom = ManyToOne(
        "UoM",
        related_name="scheduled_subscription_lines",
        on_delete="SET NULL",
        calculate="compute_scheduled_uom",
        store=False,
        description="Unit From Next Period",
    )
    scheduled_change = Char(
        calculate="compute_scheduled_change",
        store=False,
        description="Scheduled Change",
    )

    async def create(cls, records):
        # A price given with the line is a price SET for it (by its plan or by hand); one left
        # out is the product's for the period, and follows it.
        for record in records:
            if "unit_price" in record and "price_set" not in record:
                record["price_set"] = not record.ctx.get("period_priced")
        return await super().create(records)

    async def update(cls, records, **vals):
        """Stamp the stable cancellation-effective date when a line is (un)flagged for
        cancel-at-period-end, so teardown keys on a fixed paid-through date rather than the
        subscription's current_period_end (which advances when its other lines renew).

        A price written is a price set, unless it is the period's price written for the line
        (`period_priced`); a new product with no price given takes the product's again."""
        if "price_set" not in vals:
            period_priced = any(line.ctx.get("period_priced") for line in records)
            if "unit_price" in vals and not period_priced:
                vals["price_set"] = True
            elif "product" in vals:
                vals["price_set"] = False
        result = await super().update(records, **vals)
        if "cancel_at_period_end" in vals:
            flag = vals["cancel_at_period_end"]
            for line in records:
                if flag:
                    await line.fetch_related("subscription")
                    eff = (line.subscription.current_period_end
                           if line.subscription else None) or await company_today(
                               line.subscription.company_id if line.subscription else None)
                else:
                    eff = None
                await super().update([line], cancel_effective_date=eff)
        return result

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

    @Model.calculate("product", "charge_type", "cancel_at_period_end", "subscription__state")
    async def compute_portal_changeable(self):
        # Answered by the subscription's app (a server's line by Deploy), line by line: what a
        # line may change to depends on what it sells, and a page shows one subscription's few.
        # Elevated: the answer is a yes or no about the reader's own line, and working it out
        # reads the catalogue (and, for a server, the hosting records) they hold no rights on.
        await self.fetch_related("subscription")
        with elevate():
            for line in self:
                sub = line.subscription
                line.portal_changeable = bool(sub and await sub.line_change_choices(line))

    @Model.calculate("uom", "scheduled_product", "scheduled_product__product__uom")
    async def compute_scheduled_uom(self):
        await self.fetch_related("uom", "scheduled_product__product__uom")
        for line in self:
            template = line.scheduled_product.product if line.scheduled_product else None
            line.scheduled_uom = template.uom if template else line.uom

    @Model.calculate("scheduled_product", "scheduled_quantity", "scheduled_uom",
                     "subscription__current_period_end")
    async def compute_scheduled_change(self):
        """A change waiting for the period to end, in words: "Pro × 3 Users from 1 Feb 2027"."""
        await self.fetch_related("subscription", "scheduled_product", "scheduled_uom")
        number_locale = await ambient_number_locale()
        for line in self:
            sub = line.subscription
            # Scheduled only on a billing subscription, which always has a period end.
            if not sub or not sub.current_period_end or not (
                    line.scheduled_product_id or line.scheduled_quantity is not None):
                line.scheduled_change = None
                continue
            quantity = None
            if line.scheduled_quantity is not None:
                unit = line.scheduled_uom
                quantity = format_number(line.scheduled_quantity, locale=number_locale,
                                         rounding=unit.rounding if unit else None)
                if unit:
                    quantity = t("{quantity} {unit}", quantity=quantity, unit=unit.display_name)
            if line.scheduled_product_id and quantity is not None:
                line.scheduled_change = t("{product} × {quantity} from {date}",
                                          date=readable_date(sub.current_period_end),
                                          product=line.scheduled_product.display_name,
                                          quantity=quantity)
            elif line.scheduled_product_id:
                line.scheduled_change = t("{product} from {date}",
                                          date=readable_date(sub.current_period_end),
                                          product=line.scheduled_product.display_name)
            else:
                line.scheduled_change = t("Quantity {quantity} from {date}",
                                          date=readable_date(sub.current_period_end),
                                          quantity=quantity)

    @Model.calculate("subtotal", "charge_type", "subscription__interval_count", "subscription__interval_unit")
    async def compute_mrr(self):
        # Only recurring lines contribute to MRR; one-time lines never do.
        for record in self:
            if record.charge_type != "Recurring":
                record.mrr = 0.0
                continue
            net = record.subtotal  # the tax-exclusive figure — never quantity × price
            sub = record.subscription
            period_days = sub._period_days() if sub else DAYS_PER_MONTH
            record.mrr = net / period_days * DAYS_PER_MONTH

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # The same answers an invoice line gives (Account.product_line_accounts,
    # FinancialDocumentLine.product_unit_price, TaxRule.line_taxes), so a subscription
    # line and the invoices it raises price, book and tax a product identically. They used
    # to live in the form's product effect, with taxes alone copied into `create`: a line
    # added any other way billed at 0 until somebody opened it.

    @Model.calculate("product", "subscription")
    async def compute_from_product(self):
        """The unit, income account and taxes the product gives the line — the taxes under
        the subscription's own rule."""
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product", "product__product", "product__product__uom",
            "product__product__sale_taxes", "subscription", "subscription__tax_rule",
        )
        accounts = await get_model("Account").product_line_accounts([
            (line.product.product, "Sale", line.subscription.company_id if line.subscription else None)
            if line.product and line.product.product else None
            for line in lines
        ])
        TaxRule = get_model("TaxRule")
        for line, account in zip(lines, accounts):
            if not line.product:
                line.uom = None
                line.account = None
                line.taxes = []
                continue
            template = line.product.product
            line.uom = template.uom if template else None
            line.account = account
            line.taxes = await TaxRule.line_taxes(
                line.product, "Sale", line.subscription.tax_rule if line.subscription else None
            )

    @Model.calculate("product")
    async def compute_description(self):
        await self.fetch_related("product")
        for line in self:
            # A line with no product says what was typed.
            line.description = line.product.display_name if line.product else line.description

    @Model.calculate("product", "subscription")
    async def compute_unit_price(self):
        """The product's price for the subscription's billing period (`SubscriptionPrice`),
        else its list price, in the subscription's currency at its start date."""
        lines = list(self)
        if not lines:
            return
        await self.fetch_related(
            "product", "product__product", "product__product__uom", "product__product__currency",
            "product__attribute_values", "subscription", "subscription__currency",
            "subscription__company", "subscription__company__currency",
        )
        DocumentLine = get_model("FinancialDocumentLine")
        Price = get_model("SubscriptionPrice")
        for line in lines:
            if not line.product or not line.product.product:
                line.unit_price = line.unit_price if line.unit_price is not None else 0.0
                continue
            sub = line.subscription
            if sub is not None and line.charge_type == "Recurring":
                # The product's price for this subscription's billing period, where it has one.
                price = await Price.price_for(
                    line.product, sub.interval_count, sub.interval_unit, sub.currency,
                    company_id=sub.company_id, as_of_date=sub.start_date)
                if price is not None:
                    line.unit_price = price
                    continue
            line.unit_price = await DocumentLine.product_unit_price(
                line.product.product,
                "Sale",
                variant=line.product,
                currency=sub.currency if sub else None,
                company=sub.company if sub else None,
                as_of_date=sub.start_date if sub else None,
            )

    async def action_portal_change(self):
        """Portal: the customer's Change on this line — its own page, where they pick what to
        change it to and see what that bills (the subscription portal's change-line routes)."""
        return {"type": "url",
                "url": f"/portal/subscriptions/{self.subscription_id}/lines/{self.id}/change"}

    async def action_change(self):
        """Open Change Line for this line: a new product or quantity from today, with what it
        bills shown before it is confirmed (`Subscription.change_line`)."""
        await self.fetch_related("subscription")
        if self.charge_type != "Recurring":
            raise UserError(t("Only a recurring line can be changed this way."))
        if self.subscription.state not in ("Trial", "Active", "Paused"):
            raise UserError(t("This subscription can no longer be changed."))
        return {
            "type": "wizard",
            "model": "SubscriptionChangeLineWizard",
            "title": t("Change Line"),
            "ctx": {"active_id": self.id, "default_line": self.id},
        }

    @Model.ui_effect("product")
    async def update_from_product(self):
        """Clearing the product clears its derivation — this line prices every recurring
        invoice, so an old product's price and income account left on it bills forward.
        (Picking one derives the line through its computes, on every path.)"""
        if self.product:
            return
        self.description = ""
        self.uom = None
        self.unit_price = 0.0
        self.account = None
        self.taxes = []
