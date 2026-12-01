# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, timedelta


# The three reports are SNAPSHOTS of the stock as it stands, refreshed each time their screen
# opens (the action's `on_open`). Nothing refreshed them before: no button, no scheduled job —
# every customer saw them empty, forever.
#
# Read with a handful of grouped queries rather than one per stock line (a warehouse holds
# thousands), and only for stock on a shelf: positive quantities also build up on counterpart
# locations (every unit ever delivered sits on Customers), which is not stock this company holds.

DEAD_STOCK_DAYS = 180  # unmoved for this long and stock counts as dead


async def _lock(env, report):
    """One refresh of a report at a time: two people opening it together would each clear the
    table and refill it, and the second fill would sit beside the first."""
    await env.conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"inventory_report:{report}")


async def _stock_on_shelves():
    """Every positive stock line on a Storage location, as dicts, each with its `company`."""
    StockLevel = get_model("StockLevel")
    rows = await (StockLevel.filter(quantity__gt=0, location__location_type="Storage")
                  .order_by()
                  .values("product_variant__id", "location__id", "lot__id", "owner__id",
                          "package__id", "quantity")
                  .all())
    location_ids = {r["location__id"] for r in rows}
    locations = await (get_model("Location").filter(id__in=list(location_ids))
                       .prefetch_related("warehouse").all()) if location_ids else []
    company_of = {loc.id: (loc.warehouse.company_id if loc.warehouse else None) for loc in locations}
    for r in rows:
        r["company"] = company_of.get(r["location__id"])
    return rows


async def _last_moved(rows, by_lot):
    """{(variant, location[, lot]): when stock of it last moved in or out of that location}."""
    TransferMove = get_model("TransferMove")
    variants = list({r["product_variant__id"] for r in rows})
    locations = list({r["location__id"] for r in rows})
    if not variants:
        return {}
    latest = {}
    for side in ("location_from", "location_to"):
        group = ["product_variant__id", f"{side}__id"] + (["lot__id"] if by_lot else [])
        found = await (TransferMove.filter(product_variant__in=variants, **{f"{side}__in": locations})
                       .order_by().annotate(last=Max("move_date")).group_by(*group).all())
        for f in found:
            key = (f["product_variant__id"], f[f"{side}__id"]) + ((f["lot__id"],) if by_lot else ())
            if f["last"] and (key not in latest or f["last"] > latest[key]):
                latest[key] = f["last"]
    return latest


async def _todays(rows):
    """{company id: its today} — an age is counted in the days of the company holding the
    stock, not the server's or UTC's."""
    return {company: await company_today(company) for company in {r["company"] for r in rows}}


async def _days_since(moment, today, company):
    """Whole days on the company's calendar between the day a move happened there and today."""
    return max(0, (today - await company_date(moment, company)).days) if moment else 0


class InventoryAgingReport(Model):
    """
    Inventory aging report.
    """

    _verbose_name = "Inventory Aging"
    _name_field = "product_variant"
    _order_by = ["age_days DESC", "id DESC"]

    active = Boolean(default=True, description="Active")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="aging_reports",
        description="Product",
        on_delete="SET NULL",
    )
    location = ManyToOne(
        "Location",
        related_name="aging_reports",
        description="Location",
        on_delete="SET NULL",
    )
    lot = ManyToOne(
        "Lot",
        related_name="aging_reports",
        description="Lot/Serial",
        on_delete="SET NULL",
    )
    owner = ManyToOne(
        "Contact",
        related_name="aging_reports_owner",
        description="Owner",
        on_delete="SET NULL",
    )
    package = ManyToOne(
        "Package",
        related_name="aging_reports_package",
        description="Package",
        on_delete="SET NULL",
    )
    quantity = Float(default=0.0, precision="uom__rounding", description="Quantity", suffix_field="uom")
    last_move_date = Datetime(description="Last Move Date")
    age_days = Integer(default=0, description="Age (Days)")
    company = ManyToOne(
        "Company",
        related_name="aging_reports",
        description="Company",
        on_delete="SET NULL",
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="inventory_aging_rows",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    async def refresh(cls):
        """Rebuild the snapshot — on opening the screen (its action's `on_open`). Elevated: it
        is bookkeeping for every company's rows, not a read of the opener's."""
        env = env_ctx.get()
        with elevate():
            await _lock(env, "aging")
            await cls.filter().include_archived().bulk_delete()
            rows = await _stock_on_shelves()
            moved = await _last_moved(rows, by_lot=True)
            todays = await _todays(rows)
            if rows:
                await cls.create([{
                    "product_variant": r["product_variant__id"], "location": r["location__id"],
                    "lot": r["lot__id"], "owner": r["owner__id"], "package": r["package__id"],
                    "quantity": r["quantity"], "company": r["company"],
                    "last_move_date": moved.get((r["product_variant__id"], r["location__id"], r["lot__id"])),
                    "age_days": await _days_since(
                        moved.get((r["product_variant__id"], r["location__id"], r["lot__id"])),
                        todays[r["company"]], r["company"]),
                } for r in rows])


class InventoryTurnoverReport(Model):
    """
    Inventory turnover report.
    """

    _verbose_name = "Inventory Turnover"
    _name_field = "product_variant"
    _order_by = ["turnover_rate_90 DESC", "id DESC"]

    active = Boolean(default=True, description="Active")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="turnover_reports",
        description="Product",
        on_delete="SET NULL",
    )
    location = ManyToOne(
        "Location",
        related_name="turnover_reports",
        description="Location",
        on_delete="SET NULL",
    )
    quantity_on_hand = Float(default=0.0, precision="uom__rounding", description="On Hand", suffix_field="uom")
    outgoing_30 = Float(default=0.0, precision="uom__rounding", description="Outgoing (30d)", suffix_field="uom")
    outgoing_90 = Float(default=0.0, precision="uom__rounding", description="Outgoing (90d)", suffix_field="uom")
    turnover_rate_90 = Float(
        default=0.0,
        precision=4,
        description="Turnover Rate (90d)",
        hint="Outgoing 90d / On Hand.",
    )
    company = ManyToOne(
        "Company",
        related_name="turnover_reports",
        description="Company",
        on_delete="SET NULL",
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="inventory_turnover_rows",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    async def refresh(cls):
        """Rebuild the snapshot — on opening the screen (its action's `on_open`)."""
        env = env_ctx.get()
        TransferMove = get_model("TransferMove")
        with elevate():
            await _lock(env, "turnover")
            await cls.filter().include_archived().bulk_delete()
            rows = await _stock_on_shelves()
            if not rows:
                return
            # On hand per product and shelf (lots and owners summed), as the report reads.
            held = {}
            for r in rows:
                key = (r["product_variant__id"], r["location__id"])
                quantity, _company = held.get(key, (0.0, r["company"]))
                held[key] = (quantity + r["quantity"], r["company"])
            now = utc_now()
            shipped = {}
            for days in (30, 90):
                found = await (TransferMove.filter(
                    product_variant__in=list({k[0] for k in held}),
                    location_from__in=list({k[1] for k in held}),
                    move_type="Delivery", move_date__gte=now - timedelta(days=days),
                ).order_by().annotate(out=Sum("quantity"))
                 .group_by("product_variant__id", "location_from__id").all())
                shipped[days] = {(f["product_variant__id"], f["location_from__id"]): f["out"] or 0
                                 for f in found}
            await cls.create([{
                "product_variant": key[0], "location": key[1], "company": company,
                "quantity_on_hand": quantity,
                "outgoing_30": shipped[30].get(key, 0), "outgoing_90": shipped[90].get(key, 0),
                "turnover_rate_90": (shipped[90].get(key, 0) / quantity) if quantity > 0 else 0,
            } for key, (quantity, company) in held.items()])


class InventoryDeadStockReport(Model):
    """
    Dead stock report for items with no movement for a threshold.
    """

    _verbose_name = "Dead Stock"
    _name_field = "product_variant"
    _order_by = ["days_since_move DESC", "id DESC"]

    active = Boolean(default=True, description="Active")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="dead_stock_reports",
        description="Product",
        on_delete="SET NULL",
    )
    location = ManyToOne(
        "Location",
        related_name="dead_stock_reports",
        description="Location",
        on_delete="SET NULL",
    )
    quantity = Float(default=0.0, precision="uom__rounding", description="Quantity", suffix_field="uom")
    last_move_date = Datetime(description="Last Move Date")
    days_since_move = Integer(default=0, description="Days Since Move")
    threshold_days = Integer(default=180, description="Threshold (Days)")
    company = ManyToOne(
        "Company",
        related_name="dead_stock_reports",
        description="Company",
        on_delete="SET NULL",
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="inventory_dead_stock_rows",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    async def refresh(cls):
        """Rebuild the snapshot — on opening the screen (its action's `on_open`)."""
        env = env_ctx.get()
        with elevate():
            await _lock(env, "dead_stock")
            await cls.filter().include_archived().bulk_delete()
            rows = await _stock_on_shelves()
            moved = await _last_moved(rows, by_lot=False)
            todays = await _todays(rows)
            held = {}
            for r in rows:
                key = (r["product_variant__id"], r["location__id"])
                quantity, _company = held.get(key, (0.0, r["company"]))
                held[key] = (quantity + r["quantity"], r["company"])
            dead = []
            for key, (quantity, company) in held.items():
                days = await _days_since(moved.get(key), todays[company], company)
                if days >= DEAD_STOCK_DAYS:
                    dead.append({"product_variant": key[0], "location": key[1], "company": company,
                                 "quantity": quantity, "last_move_date": moved.get(key),
                                 "days_since_move": days, "threshold_days": DEAD_STOCK_DAYS})
            if dead:
                await cls.create(dead)
