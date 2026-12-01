# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Turning document lines into what Stripe Tax reads, and its answer back into line taxes —
one answer for invoices and, through the sales bridge, for quotations."""
from fullfinity.engine.base import UserError, t
from fullfinity.engine.utils import round_float


def line_price(line, currency) -> float:
    """The line's amount before tax, as entered: quantity × price, less its discount. That
    is the net once the line's taxes are Stripe's, which are always charged on top."""
    rounding = (currency.rounding if currency else None) or 0.01
    amount = line.quantity * line.unit_price * (1 - line.discount / 100.0)
    return round_float(amount, rounding=rounding)


def whole_quantity(quantity):
    """Stripe's quantity is a whole number, used only to show a unit price in its reports.
    A fractional quantity (3.5 kg) is left out — the amount is what is taxed."""
    if quantity and float(quantity).is_integer() and quantity > 0:
        return int(quantity)
    return None


def product_tax_code(product):
    if product is None or not product.stripe_tax_code_id:
        return None
    return product.stripe_tax_code.code


def stripe_tax_items(lines, priced, currency=None):
    """What to send Stripe: each line with a positive amount, as `(line, amount)`.

    Stripe takes no negative line. A discount line (a coupon, a promotion) instead lowers
    the lines it discounts, in proportion, so Stripe taxes what is actually charged; the
    discount line then carries the same taxes, levied on its negative amount. That works
    only when every discounted line is taxed alike — `apply_line_taxes` refuses otherwise.
    """
    positive = [(line, priced[line.id]) for line in lines if priced[line.id] > 0]
    discounts = [line for line in lines if priced[line.id] < 0]
    total = sum(amount for _line, amount in positive)
    off = -sum(priced[line.id] for line in discounts)
    if not positive:
        return [], discounts
    if off >= total:
        raise UserError(t("The discounts on this document are larger than what it sells, so "
                          "there is nothing for Stripe to tax."))
    if not off:
        return positive, discounts
    # Shares are stated to the document currency's own step (whole yen, three-decimal
    # dinars) — the last line takes the remainder, so they add up to the discount exactly.
    rounding = (currency.rounding if currency else None) or 0.01
    sent, remaining = [], off
    for index, (line, amount) in enumerate(positive):
        share = remaining if index == len(positive) - 1 else round_float(off * amount / total, rounding=rounding)
        remaining = round_float(remaining - share, rounding=rounding)
        sent.append((line, round_float(amount - share, rounding=rounding)))
    return sent, discounts


async def apply_line_taxes(lines, taxes_by_line, discounts):
    """Put Stripe's taxes on the lines: its jurisdictions on each line sent, and on each
    discount line the taxes of the lines it lowered."""
    for line in lines:
        if line.id in taxes_by_line:
            await line.update(taxes=[["set", [tax.id for tax in taxes_by_line[line.id]]]])
    if discounts:
        sets = {tuple(sorted(tax.id for tax in taxes)) for taxes in taxes_by_line.values()}
        if len(sets) > 1:
            raise UserError(t(
                "A discount line spreads over products Stripe taxes differently, so it cannot "
                "carry one set of taxes. Give the discount on the product lines instead (their "
                "Discount %), or split the document."))
        shared = list(sets.pop()) if sets else []
        for line in discounts:
            await line.update(taxes=[["set", shared]])


async def stripe_tax_address(contact):
    """`contact`'s address as Stripe reads it, or a UserError naming what is missing."""
    if contact is None:
        raise UserError(t("Stripe Tax needs the customer's address."))
    await contact.fetch_related("country", "state")
    country = contact.country.iso_alpha_2() if contact.country else ""
    if not country:
        raise UserError(t("Stripe Tax needs a country on {name}'s address.", name=contact.display_name))
    if country == "US" and not contact.zip:
        raise UserError(t("Stripe Tax needs a ZIP code on {name}'s address to find the right "
                          "rates.", name=contact.display_name))
    state = (contact.state.code or "") if contact.state else ""
    return {
        "line1": contact.street or None,
        "line2": contact.street2 or None,
        "city": contact.city or None,
        "state": state.split("-", 1)[-1] or None,
        "postal_code": contact.zip or None,
        "country": country,
    }
