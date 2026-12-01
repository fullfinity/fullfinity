# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float

from ._adjustments import INVOICE_ALLOWANCES


class InvoiceDiscountWizard(Model):
    """Add Discount — a discount on a draft invoice as a whole, given as a percentage or an
    amount.

    A document's total is its lines, so the discount becomes lines: one negative line per
    set of taxes the invoice's items carry, each carrying those taxes, so tax is charged on
    what the customer pays (a discount across 19% and 7% goods lowers both). Each line is
    marked as an invoice-wide adjustment, which is how an e-invoice states it — a
    document-level allowance per VAT category (EN 16931 BG-20) rather than an item. The
    same shape the coupon discount an order carries onto its invoice already takes.
    """

    _verbose_name = "Add Discount"
    _transient = True

    document = ManyToOne(
        "FinancialDocument",
        related_name="discount_wizards",
        required=True,
        description="Invoice",
        on_delete="CASCADE",
    )
    currency = ManyToOne(
        "Currency",
        related_name="invoice_discount_wizards",
        description="Currency",
        related_field="document__currency",
        store=False,
        on_delete="SET NULL",
    )
    items_amount = Monetary(
        description="Items Before Discount",
        currency_field="currency",
        calculate="compute_items_amount",
        store=False,
        hint="The untaxed amount of the invoice's items — what the discount is taken off.",
    )
    discount_type = Selection(
        choices=["Percentage", "Fixed"],
        default="Percentage",
        required=True,
        description="Discount Type",
    )
    percentage = Float(
        nullable=True,
        description="Discount %",
        hint="The percentage of the items' untaxed amount to take off.",
    )
    amount = Monetary(
        nullable=True,
        description="Discount Amount",
        currency_field="currency",
        hint="The untaxed amount to take off, shared over the items in proportion to their amounts.",
    )
    reason = Selection(
        choices=INVOICE_ALLOWANCES,
        default="Discount",
        required=True,
        description="Reason",
        hint="Why the invoice is discounted — stated on the e-invoice beside the amount.",
    )

    @Model.calculate("document")
    async def compute_items_amount(self):
        for record in self:
            groups = await record._item_groups() if record.document_id else {}
            record.items_amount = sum(group["net"] for group in groups.values())

    @Model.ui_effect("discount_type")
    async def on_discount_type_change(self):
        """Only the input the chosen type reads stays filled."""
        if self.discount_type == "Percentage":
            self.amount = None
        else:
            self.percentage = None

    async def _item_groups(self) -> dict:
        """The invoice's ITEMS grouped by the set of taxes they carry:
        {tax ids: {"net", "taxes", "account"}}. Sections, notes and earlier adjustment lines
        are not items, so a second discount is never taken off the first."""
        await self.fetch_related("document", "document__lines", "document__lines__taxes")
        groups = {}
        for line in self.document.lines or []:
            if line.display_type != "Product" or line.adjustment:
                continue
            key = tuple(sorted(tax.id for tax in (line.taxes or [])))
            group = groups.setdefault(key, {"net": 0.0, "taxes": list(line.taxes or []), "account": line.account_id})
            group["net"] += line.subtotal
        return groups

    async def action_apply(self):
        """Add the discount lines to the invoice — one per set of taxes its items carry."""
        await self.fetch_related("document", "document__currency")
        document = self.document
        if document.state != "Draft":
            raise UserError(t("A discount can only be added to a draft document."))
        currency = document.currency
        rounding = (currency.rounding if currency else None) or 0.01
        groups = {key: group for key, group in (await self._item_groups()).items() if group["net"] > 0}
        base = sum(group["net"] for group in groups.values())
        if base <= 0:
            raise UserError(t("This document has no items to discount."))

        percent = None
        if self.discount_type == "Percentage":
            if self.percentage is None or self.percentage <= 0 or self.percentage > 100:
                raise UserError(t("Enter a discount percentage greater than 0 and at most 100."))
            percent = self.percentage
            shares = {key: round_float(group["net"] * percent / 100.0, rounding=rounding) for key, group in groups.items()}
        else:
            if self.amount is None or self.amount <= 0:
                raise UserError(t("Enter a discount amount greater than 0."))
            if self.amount > base + rounding / 2:
                raise UserError(t("The discount cannot be more than the items' untaxed amount."))
            # In proportion to each group's amount; the last absorbs the rounding, so the
            # shares sum to exactly what was asked.
            shares, given = {}, 0.0
            keys = list(groups)
            for key in keys[:-1]:
                shares[key] = round_float(self.amount * groups[key]["net"] / base, rounding=rounding)
                given += shares[key]
            shares[keys[-1]] = round_float(self.amount - given, rounding=rounding)

        Account = get_model("Account")
        Tax = get_model("Tax")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        await document.fetch_related("lines")
        sequence = max((line.sequence for line in document.lines or []), default=0) + 10
        # The line's wording, printed on the invoice: the reason, and the rate it was given at.
        description = (
            t("{reason} {percent}%", reason=self.reason, percent=f"{percent:g}") if percent is not None else self.reason
        )
        for key, share in shares.items():
            if share <= 0:
                continue
            group = groups[key]
            # Against the revenue it reduces — the account these items were billed to.
            account = group["account"] or (
                await Account.resolve_role("default_income", company_id=document.company_id, required=True)
            ).id
            # `share` is a NET reduction; enter the price that nets to it (an inclusive tax
            # is held in the entered price).
            price = await Tax.price_for_net(group["taxes"], share, currency=currency)
            await FinancialDocumentLine.create(
                financial_document=document.id,
                description=description,
                quantity=1.0,
                unit_price=-price,
                account=account,
                taxes=[["set", list(key)]],
                sequence=sequence,
                adjustment=self.reason,
                adjustment_percent=percent,
            )
            sequence += 10
        return {"type": "close", "reload": True}
