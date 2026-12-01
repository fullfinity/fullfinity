# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Stripe Tax on quotations and sales orders.

A quotation states what the customer will pay, so its tax is Stripe's too: Calculate Tax asks
Stripe while it is a quote, and confirming does it once more, so the order carries the tax
the customer agreed to. Nothing is reported to Stripe from an order — a sale is reported when
its invoice is posted, which calculates again (the address or the lines may have changed).
"""
from fullfinity.engine.base import *
from fullfinity.enterprise.tax_stripe.models._stripe_tax_lines import (
    apply_line_taxes,
    line_price,
    product_tax_code,
    stripe_tax_address,
    stripe_tax_items,
    whole_quantity,
)

_QUOTE_STATES = ("Quote", "Sent")


class SaleOrderStripeTax(Model):
    __inherit__ = "SaleOrder"

    stripe_tax_amount = Monetary(
        currency_field="currency", nullable=True, clone=False, readonly=True,
        description="Tax Stripe Calculated",
        hint="Stripe's own total for this order's tax, from its last calculation.",
    )
    stripe_tax_applies = Boolean(calculate="calc_stripe_tax_applies", store=False,
                                 description="Stripe Tax Applies")

    @Model.calculate("company")
    async def calc_stripe_tax_applies(self):
        Integration = get_model("Integration")
        enabled = {}
        for company_id in {record.company_id for record in self if record.company_id}:
            enabled[company_id] = bool(await Integration.stripe_tax_for(company_id))
        for record in self:
            record.stripe_tax_applies = enabled.get(record.company_id, False)

    async def action_stripe_calculate_tax(self):
        """Calculate Tax: ask Stripe for this quotation's tax now, and put it on the lines."""
        if self.state not in _QUOTE_STATES:
            raise UserError(t("Tax can be recalculated only on a quotation."))
        integration = await get_model("Integration").stripe_tax_for(self.company_id)
        if integration is None:
            raise UserError(t("Stripe Tax is not switched on for this company."))
        with as_company(self.company_id):
            await self._stripe_tax_apply(integration)
        return {"type": "notify", "color": "green", "message": t("Tax calculated by Stripe.")}

    async def action_confirm(self):
        if self.state in _QUOTE_STATES and self.company_id:
            integration = await get_model("Integration").stripe_tax_for(self.company_id)
            if integration is not None:
                with as_company(self.company_id):
                    await self._stripe_tax_apply(integration)
        return await super().action_confirm()

    async def _stripe_tax_apply(self, integration):
        await self.fetch_related("lines", "lines__product", "lines__product__stripe_tax_code",
                                 "currency", "contact", "delivery_address")
        lines = [line for line in self.lines if line.display_type == "Product"]
        priced = {line.id: line_price(line, self.currency) for line in lines}
        sent, discounts = stripe_tax_items(lines, priced)
        if not sent:
            with elevate():
                await self.update(stripe_tax_amount=0.0)
            return
        items = [
            {"reference": str(line.id), "amount": amount, "quantity": whole_quantity(line.quantity),
             "tax_code": product_tax_code(line.product)}
            for line, amount in sent
        ]
        result = await integration.stripe_tax_calculate(
            self.currency.name, await stripe_tax_address(self.delivery_address or self.contact), items,
            exempt=bool(self.contact and self.contact.stripe_tax_exempt),
        )
        Tax = get_model("Tax")
        taxes_by_line = {}
        for line, amount in sent:
            answer = result["lines"].get(str(line.id)) or {"breakdown": []}
            taxes_by_line[line.id] = [
                await Tax.stripe_jurisdiction_tax(self.company_id, entry, amount)
                for entry in answer["breakdown"] if entry["amount"]
            ]
        await apply_line_taxes(lines, taxes_by_line, discounts)
        with elevate():
            await self.update(stripe_tax_amount=result["tax"])
