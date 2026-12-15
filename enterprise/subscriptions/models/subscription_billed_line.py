# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FkSubscriptionBilledLineTax(Model):
    """Junction table for the taxes a subscription line was billed with."""

    _verbose_name = "Billed Subscription Line Tax"

    billed_line = ManyToOne("SubscriptionBilledLine", related_name="billed_line_taxes",
                            on_delete="CASCADE")
    tax = ManyToOne("Tax", related_name="subscription_billed_line_taxes", on_delete="CASCADE")


class FkSubscriptionBilledLineInvoiceLine(Model):
    """Junction table for the invoice lines that billed a subscription line this period."""

    _verbose_name = "Billed Subscription Line Invoice Line"

    billed_line = ManyToOne("SubscriptionBilledLine", related_name="billed_line_invoice_lines",
                            on_delete="CASCADE")
    invoice_line = ManyToOne("FinancialDocumentLine", related_name="subscription_billed_line_links",
                             on_delete="CASCADE")


class SubscriptionBilledLine(Model):
    """What one subscription line was billed at for the current period — the baseline a
    mid-period change is prorated against, line by line.

    A copy, not a flag on the line, on purpose: a line removed mid-period (a plan change
    replacing its lines, Deploy dropping its storage line, a manager deleting a row) must still
    be credited for the days left, and its row is gone by the time the change is settled. The
    copy keeps what was billed — product, unit, price, taxes, account — so the credit names it
    exactly. `line` is cleared when the line is deleted, which is how a removal is recognised.

    Written only by `Subscription._rebaseline_billing`: whenever a period is billed, after
    every settled change, and when a Trial or Paused subscription changes without proration.
    """

    _verbose_name = "Billed Subscription Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]

    subscription = ManyToOne(
        "Subscription",
        related_name="billed_lines",
        required=True,
        description="Subscription",
        on_delete="CASCADE",
    )
    line = ManyToOne(
        "SubscriptionLine",
        related_name="billed_as",
        description="Subscription Line",
        on_delete="SET NULL",
        hint="Blank once the line has been removed: its unused days are credited.",
    )
    sequence = Integer(default=10, description="Sequence")
    from_plan = Boolean(
        default=False,
        description="From the Plan",
        hint="The line was seeded from the subscription's plan, so a plan change replaces it.",
    )
    product = ManyToOne(
        "ProductVariant",
        related_name="subscription_billed_lines",
        description="Product",
        on_delete="SET NULL",
    )
    description = Text(description="Description", required=True)
    quantity = Float(description="Quantity", default=1.0, precision="uom__rounding", suffix_field="uom")
    uom = ManyToOne(
        "UoM",
        related_name="subscription_billed_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
    )
    unit_price = Monetary(description="Unit Price", currency_field="currency")
    discount = Float(description="Discount", default=0.0)
    account = ManyToOne(
        "Account",
        related_name="subscription_billed_lines",
        description="Income Account",
        on_delete="SET NULL",
    )
    taxes = ManyToMany(
        "Tax",
        through="FkSubscriptionBilledLineTax",
        through_fields=("billed_line", "tax"),
        related_name="subscription_billed_lines",
        description="Taxes",
    )
    subtotal = Monetary(description="Subtotal", currency_field="currency")
    # Which invoice lines billed this line for the current period: the period invoice's line,
    # then each proration invoice line charged for it since. A credit for the line gives back
    # from these (`Subscription._credit_pieces`), so a credit note names the invoice that
    # billed what it credits — not whichever invoice of the subscription happens to be newest.
    billed_by = ManyToMany(
        "FinancialDocumentLine",
        through="FkSubscriptionBilledLineInvoiceLine",
        through_fields=("billed_line", "invoice_line"),
        related_name="subscription_billed_lines",
        description="Billed By",
    )

    currency = ManyToOne(
        "Currency",
        related_name="subscription_billed_lines",
        description="Currency",
        store=False,
        related_field="subscription__currency",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="subscription_billed_lines",
        description="Company",
        related_field="subscription__company",
        on_delete="CASCADE",
    )
