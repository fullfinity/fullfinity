# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for building provider-agnostic shipment/address payloads.

Prefixed with `_` so it is not picked up by model discovery; imported relatively
by the SaleOrder and Transfer extensions. Weights are in kg, dimensions in cm —
each carrier provider converts to its own required units.
"""

from fullfinity.engine.base import UserError, as_company, company_today, get_model, t
from fullfinity.engine.currency_convert import amount_in


# The EU customs union (with Monaco, inside its customs territory): goods cross between
# these without a customs declaration. The ONE list — every carrier asks
# `Integration.crosses_customs_border`, never its own copy.
EU_CUSTOMS_UNION = frozenset({
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE",
    "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE", "MC",
})

# Why the goods are exported, as the shipment carries it. Each carrier maps these onto its
# own vocabulary; nothing outside this list is ever sent.
EXPORT_REASONS = ("Sale", "Gift", "Sample", "Return", "Other")


async def carrier_amount_in(amount, code, to_currency, company_id):
    """A carrier's figure — held in the currency it NAMED (an ISO code) — in `to_currency`.

    A carrier quotes in its own billing currency: a GBP DHL account rates a EUR order in
    GBP. Copying that number onto the order is the same amount wearing the wrong symbol.
    An unnamed currency is taken as already right (nothing to convert from); a named one
    this database does not hold is refused rather than guessed."""
    if not code or not amount:
        return amount
    source = await get_model("Currency").filter(name=code).include_archived().first()
    if source is None:
        raise UserError(t(
            "The carrier charged in {currency}, which is not a currency in this database. "
            "Add it under Currencies, with an exchange rate.", currency=code,
        ))
    return await amount_in(amount, source, to_currency, company_id)


def crosses_customs_border(origin: str, destination: str) -> bool:
    """Whether goods moving between two countries must be declared to customs."""
    if not origin or not destination or origin == destination:
        return False
    return not (origin in EU_CUSTOMS_UNION and destination in EU_CUSTOMS_UNION)


async def _customs_line(variant, quantity: float, unit_value: float) -> dict:
    """One product as customs sees it: what it is, its HS code and where it was made,
    how many, their value each and their net weight (kg, for the whole line)."""
    await variant.fetch_related("product", "product__origin_country")
    product = variant.product
    origin = product.origin_country.iso_alpha_2() if product and product.origin_country else ""
    weight = await variant.effective_shipping_weight() * quantity
    return {
        "product": variant.name or (product.name if product else ""),
        "description": (product.name if product else variant.name) or "",
        "hs_code": ((product.hs_code if product else "") or "").replace(".", "").replace(" ", ""),
        "origin_country": origin or "",
        "quantity": quantity,
        "unit_value": unit_value,
        "weight": weight,
    }


def _customs_block(*, origin, destination, currency, reference, incoterm, reason, lines, invoice_date) -> dict:
    return {
        "required": crosses_customs_border(origin, destination),
        "currency": currency,
        "invoice_number": (reference or "")[:35],
        "invoice_date": invoice_date.isoformat(),
        "incoterm": incoterm or "DAP",
        "export_reason": reason if reason in EXPORT_REASONS else "Other",
        "lines": lines,
    }


async def contact_to_address(contact) -> dict:
    """Normalize a Contact record into the address dict the shipping hooks expect."""
    if not contact:
        return {}
    await contact.fetch_related("state", "country")
    state = ""
    if contact.state:
        state = contact.state.code or contact.state.name or ""
    # Every carrier names countries by ISO alpha-2 ("DE"); `Country.code` holds alpha-3
    # ("DEU"), which DHL's two-character field, FedEx and UPS all refuse.
    country_code = contact.country.iso_alpha_2() if contact.country else ""
    return {
        "name": contact.name or "",
        "company": contact.name or "",
        "street": contact.street or "",
        "street2": contact.street2 or "",
        "city": contact.city or "",
        "state": state,
        "zip": contact.zip or "",
        "country_code": country_code,
        "phone": contact.phone or "",
        "email": contact.email or "",
    }


async def build_packages_from_sale_lines(lines) -> list:
    """Collapse sale order lines into a single package dict (weight + value).

    A default parcel with no dimensions — carriers accept dimensionless parcels
    and rate on billable weight. Fulfilment (Transfer) rates the real boxes, or
    estimates them from the packs the goods were ordered in (`_planned_parcels`),
    so the quote here is the rougher of the two. It stays weight-only deliberately:
    the pack a line was ordered in is declared by the sale_inventory bridge, which
    this module does not depend on.
    """
    total_weight = 0.0
    total_value = 0.0
    for line in lines or []:
        if line.is_shipping_line:
            continue
        qty = line.quantity
        await line.fetch_related("product_variant")
        variant = line.product_variant
        if variant:
            # A kit line names the BUNDLE's variant, so this rolls up from its bill rather
            # than reading a weight typed onto something that never ships as itself. Keeps
            # this estimate on the same footing as `_planned_parcels`, which weighs the
            # component rows the explosion actually produces.
            total_weight += await variant.effective_shipping_weight() * qty
        total_value += line.unit_price * qty
    if total_weight <= 0:
        total_weight = 1.0  # never rate a zero-weight parcel
    return [{"weight": total_weight, "length": 0.0, "width": 0.0, "height": 0.0, "value": total_value}]


# How many boxes a pre-pack estimate may claim before it stops being a per-box estimate
# and becomes one aggregate parcel (see `_planned_parcels`).
_MAX_ESTIMATED_PARCELS = 50


def _parcel(weight, package_type=None, value=0.0) -> dict:
    """One parcel dict, taking its dimensions from a PackageType when there is one."""
    return {
        "weight": weight,
        "length": package_type.length if package_type else 0.0,
        "width": package_type.width if package_type else 0.0,
        "height": package_type.height if package_type else 0.0,
        "value": value,
    }


async def _packed_parcels(transfer) -> list:
    """Parcels for a transfer that has actually been packed.

    Packing writes the box onto each line's `result_package` (the scan-to-pack flow);
    a package can also be declared on the transfer up front as a PackageLevel. Both
    are the same physical box, so read both and de-duplicate — reading only one is how
    a packed shipment ends up rated as a single dimensionless parcel.
    """
    await transfer.fetch_related("package_levels", "lines")
    packages = {}
    for level in transfer.package_levels or []:
        await level.fetch_related("package", "package__package_type")
        if level.package:
            packages[level.package.id] = level.package
    for line in transfer.lines or []:
        if not line.result_package_id or line.result_package_id in packages:
            continue
        await line.fetch_related("result_package", "result_package__package_type")
        packages[line.result_package.id] = line.result_package
    return [_parcel(pkg.shipping_weight or 1.0, pkg.package_type) for pkg in packages.values()]


async def _planned_parcels(transfer) -> list:
    """Estimated parcels for a transfer that hasn't been packed yet.

    Rating before packing still has to quote something. A plan ordered in packs
    already names the box it ships in, so it rates as that many boxes at that box's
    dimensions — dimensional weight and box-type surcharges are real money, and a
    single dimensionless parcel systematically under-quotes them. Anything with no
    packaging collapses into one dimensionless parcel, as before.
    """
    await transfer.fetch_related("plans")
    parcels = []
    loose_weight = 0.0
    loose_value = 0.0
    for plan in transfer.plans or []:
        await plan.fetch_related("product_variant", "product_variant__product", "packaging")
        variant = plan.product_variant
        if not variant:
            continue
        qty = plan.quantity
        await variant.fetch_related("product")
        # Plan rows are already the physical goods (a kit's explosion produced them), so this
        # resolves the variant/template override and short-circuits without touching a bill.
        # Read through the same accessor as the estimate so the two cannot drift apart.
        unit_weight = await variant.effective_shipping_weight()
        value = variant.product.sale_price * qty if variant.product else 0.0

        packaging = plan.packaging
        pack_size = packaging.qty if packaging else 0.0
        if not packaging or pack_size <= 0:
            loose_weight += unit_weight * qty
            loose_value += value
            continue

        await packaging.fetch_related("package_type")
        ptype = packaging.package_type
        # Whole boxes plus whatever is left over — a part-filled box still ships as a box.
        full_packs = int(qty // pack_size)
        remainder = qty - full_packs * pack_size
        tare = ptype.base_weight if ptype else 0.0
        per_unit_value = value / qty if qty else 0.0
        for _ in range(full_packs):
            parcels.append(_parcel(unit_weight * pack_size + tare, ptype, per_unit_value * pack_size))
        if remainder > 1e-9:
            parcels.append(_parcel(unit_weight * remainder + tare, ptype, per_unit_value * remainder))

    if loose_weight > 0 or loose_value > 0 or not parcels:
        parcels.append(_parcel(loose_weight if loose_weight > 0 else 1.0, None, loose_value))

    # A small pack size against a large quantity can imply hundreds of boxes, which no
    # carrier will quote in one request. Collapse to a single parcel rather than send a
    # truncated list — the estimate loses its dimensions, never any weight or value.
    if len(parcels) > _MAX_ESTIMATED_PARCELS:
        return [
            _parcel(
                sum(p["weight"] for p in parcels),
                None,
                sum(p["value"] for p in parcels),
            )
        ]
    return parcels


async def _transfer_customs(transfer, origin: str, destination: str) -> dict:
    """The customs declaration for a delivery: one line per product leaving.

    Quantities are what ships (`done_qty` once picked, the demand before). A product sold on
    an order is declared at the price it was sold for — the order line's subtotal, so a
    discount reaches customs — in the order's currency. Anything not sold as itself (a
    kit's components, a delivery raised by hand) is declared at its list price, converted
    into that same currency: one invoice carries one currency.
    """
    await transfer.fetch_related("plans", "lines", "company", "company__currency")
    # What has been picked, per plan — read off the move lines rather than the plan's
    # computed (unstored) total, which nothing guarantees is loaded here.
    done = {}
    for move in transfer.lines or []:
        if move.transfer_plan_id:
            done[move.transfer_plan_id] = done.get(move.transfer_plan_id, 0.0) + move.done_qty
    company_currency = transfer.company.currency if transfer.company else None
    plans = []
    order = None
    for plan in transfer.plans or []:
        await plan.fetch_related("product_variant", "product_variant__product", "sale_line",
                                 "sale_line__order", "sale_line__order__currency",
                                 "sale_line__order__incoterm")
        if not plan.product_variant:
            continue
        product = plan.product_variant.product
        if product and product.supply_type == "Services":
            continue
        plans.append(plan)
        if order is None and plan.sale_line and plan.sale_line.order:
            order = plan.sale_line.order
    currency = (order.currency if order else None) or company_currency
    lines = []
    for plan in plans:
        # Once anything is picked, what ships is what was picked; before, the demand.
        quantity = done.get(plan.id, 0.0) if any(done.values()) else plan.quantity
        if quantity <= 0:
            continue
        sold = plan.sale_line
        if sold and sold.product_variant_id == plan.product_variant_id and sold.quantity > 0:
            await sold.fetch_related("order", "order__currency")
            unit_value = await amount_in(sold.subtotal / sold.quantity, sold.order.currency,
                                         currency, transfer.company_id)
        else:
            # The list price is company-scoped (read for the delivery's company) and held in
            # the product's own currency.
            with as_company(transfer.company_id):
                product = await get_model("Product").filter(
                    id=plan.product_variant.product_id).prefetch_related("currency").first()
                list_price = product.sale_price if product else 0.0
            unit_value = await amount_in(list_price, (product.currency if product else None) or company_currency,
                                         currency, transfer.company_id)
        lines.append(await _customs_line(plan.product_variant, quantity, unit_value))
    return _customs_block(
        origin=origin, destination=destination,
        currency=currency.name if currency else "",
        reference=(order.name if order else None) or transfer.name,
        incoterm=order.incoterm.code if order and order.incoterm else "",
        reason="Sale" if order else "Other",
        lines=lines,
        invoice_date=await company_today(transfer.company_id),
    )


async def build_sale_customs(order, lines, origin: str, destination: str) -> dict:
    """The customs declaration a QUOTE is rated with: the order's goods lines, at the
    prices on the order, in its currency."""
    await order.fetch_related("currency", "incoterm")
    customs_lines = []
    for line in lines or []:
        if line.is_shipping_line or line.quantity <= 0:
            continue
        await line.fetch_related("product_variant", "product_variant__product")
        variant = line.product_variant
        if not variant or (variant.product and variant.product.supply_type == "Services"):
            continue
        customs_lines.append(await _customs_line(variant, line.quantity, line.subtotal / line.quantity))
    return _customs_block(
        origin=origin, destination=destination,
        currency=order.currency.name if order.currency else "",
        reference=order.name, incoterm=order.incoterm.code if order.incoterm else "",
        reason="Sale", lines=customs_lines,
        invoice_date=await company_today(order.company_id),
    )


async def build_shipment_from_transfer(transfer) -> dict:
    """Assemble the shipment dict for an outbound Transfer.

    Prefers the real packed boxes (with their PackageType dimensions) when the
    transfer has been packed; otherwise estimates parcels from the demand plans.
    The `customs` block declares the goods themselves — see `Integration.customs_declaration`.
    """
    await transfer.fetch_related("contact", "warehouse", "company")
    ship_to = await contact_to_address(transfer.contact)
    ship_from = {}
    if transfer.warehouse:
        await transfer.warehouse.fetch_related("contact")
        ship_from = await contact_to_address(transfer.warehouse.contact)

    packages = await _packed_parcels(transfer) or await _planned_parcels(transfer)

    total_value = sum(p.get("value", 0.0) for p in packages)
    currency = ""
    if transfer.company:
        await transfer.company.fetch_related("currency")
        currency = transfer.company.currency.name if transfer.company.currency else ""

    customs = await _transfer_customs(
        transfer, ship_from.get("country_code", ""), ship_to.get("country_code", ""))
    if customs["lines"]:
        # Declared value and parcel value are the same goods: say it once, in the
        # declaration's currency, so a carrier never sees two different totals.
        total_value = sum(line["quantity"] * line["unit_value"] for line in customs["lines"])
        currency = customs["currency"] or currency

    return {
        "ship_from": ship_from,
        "ship_to": ship_to,
        "packages": packages,
        "total_value": total_value,
        "currency": currency,
        "reference": transfer.name or "",
        "customs": customs,
    }
