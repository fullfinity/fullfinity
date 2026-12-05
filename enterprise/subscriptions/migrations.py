# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Subscriptions data migrations — hooks referenced by `data` ledger entries."""


async def staff_no_longer_read_subscriptions(env):
    """`data` id=1: every staff user used to be given the Subscriptions user role (the
    ordinary staff group implied it), so every employee could open the company's recurring
    revenue. The role is now assigned like any other app's. Removing the link from the data
    file stops a new install making it; this removes the one an existing database made.
    Users who were given the role directly keep it. Runs once per database."""
    from fullfinity.engine.base import elevate, get_model

    Group = get_model("Group")
    with elevate():
        staff = await Group.filter(identifier="core_internal").first()
        role = await Group.filter(identifier="subscriptions_user").first()
        if staff and role:
            await staff.update(implied_groups=[["unlink", [role.id]]])


async def billing_period_to_supply_period(env):
    """`data` id=2: carry each subscription invoice's billing period into its supply period.

    Subscriptions used to stamp the period an invoice bills on fields of their own
    (`subscription_period_start` / `_end`). Invoicing now owns the supply period every
    invoice states — printed, and in the e-invoice — and a subscription's billing period is
    exactly that, so the copy is gone. Runs BEFORE the ledger entries that drop the old
    columns; an invoice that already states a supply period keeps it. Idempotent, and a
    no-op on a database whose columns are already gone.
    """
    from fullfinity.engine.db import quote_identifier

    conn = env.conn
    table = env.model_registry["FinancialDocument"]["_table_name"]
    has_old = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = $1 AND column_name = 'subscription_period_start'",
        table,
    )
    if not has_old:
        return
    table_q = quote_identifier(table)
    await conn.execute(
        f"UPDATE {table_q} SET supply_date = subscription_period_start, "
        f"supply_end_date = subscription_period_end "
        f"WHERE subscription_period_start IS NOT NULL AND supply_date IS NULL"
    )


async def record_what_each_line_was_billed(env):
    """`data` id=5: give every running subscription the per-line record of what its current
    period was billed for, which a mid-period change is now prorated against line by line.

    Before, only the total was kept (`billed_recurring_net`). Each running subscription's
    recurring lines in force are recorded as billed. Where the total differs from them — lines
    edited since the period was billed and not yet applied — one more row, belonging to no line,
    holds the difference, so applying those edits still bills or credits it. A draft, or one
    with nothing billed, gets nothing. Idempotent: a subscription that has the record is left
    alone."""
    from fullfinity.engine.base import elevate, get_model, t
    from fullfinity.engine.utils import money_is_zero

    Subscription = get_model("Subscription")
    Billed = get_model("SubscriptionBilledLine")
    with elevate():
        subs = await Subscription.filter(
            state__in=["Trial", "Active", "Paused"]).prefetch_related("lines", "currency").all()
        recorded = {row.subscription_id for row in await Billed.filter(
            subscription__id__in=[sub.id for sub in subs]).all()} if subs else set()
        for sub in subs:
            if sub.id in recorded or money_is_zero(sub.billed_recurring_net, sub.currency):
                continue
            billed_net = sub.billed_recurring_net
            lines = sub._lines_in_force()
            await sub._rebaseline_billing(lines)
            rest = billed_net - sum(line.subtotal for line in lines)
            if not money_is_zero(rest, sub.currency):
                await Billed.create(
                    subscription=sub.id, sequence=10000,
                    description=t("Billed before this subscription's lines were last changed"),
                    quantity=1.0, unit_price=rest, subtotal=rest,
                )
            await Subscription.update([sub], billed_recurring_net=billed_net)


async def mark_the_line_sold_by_the_unit(env):
    """`data` id=6: mark which line a plan and a subscription are sold by the unit (`per_unit`).

    A quantity change — Change Quantity, a plan change's quantity, what a customer buys more of —
    used to set the first recurring line, whatever it was. A line now says whether it is priced
    per unit, and only such lines take the quantity. So that nothing behaves differently until
    someone marks the lines, each plan's and each subscription's first recurring line (by
    position) is marked, as the one that took the quantity before. Idempotent: a plan or a
    subscription that already has a line marked is left alone."""
    from fullfinity.engine.base import elevate, get_model

    async def mark(Model, owner):
        lines = await Model.filter(charge_type="Recurring").order_by(
            f"{owner} ASC", "sequence ASC", "id ASC").all()
        marked = {_owner_id(line, owner) for line in lines if line.per_unit}
        first = {}
        for line in lines:
            first.setdefault(_owner_id(line, owner), line)
        todo = [line for key, line in first.items() if key not in marked]
        if todo:
            await Model.update(todo, per_unit=True)

    with elevate():
        await mark(get_model("PlanLine"), "plan")
        await mark(get_model("SubscriptionLine"), "subscription")


def _owner_id(line, owner):
    # The FK id of the line's owner: `plan_id` on a plan line, `subscription_id` on a
    # subscription line — the two kinds this migration walks, named explicitly.
    return line.plan_id if owner == "plan" else line.subscription_id


async def price_products_per_period(env):
    """`data` id=7: give subscription products their price per billing period.

    A product's price for a period used to live only on the plans that sell it. Each recurring
    plan line selling a product gives that product a price for its plan's period (and currency),
    where every plan selling it on that period agrees on the price and gives no discount; where
    plans disagree, nothing is guessed. A product's single variant is priced for the product; one
    of several variants is priced for that variant (a tier). Every existing subscription line is
    marked as having its price set, so nothing already sold is repriced. Idempotent: a period
    price already there is left alone."""
    from fullfinity.engine.base import elevate, get_model

    Price = get_model("SubscriptionPrice")
    Variant = get_model("ProductVariant")
    with elevate():
        lines = await get_model("PlanLine").filter(
            charge_type="Recurring", product__isnull=False).prefetch_related("plan").all()
        seen = {}
        for line in lines:
            plan = line.plan
            if plan is None or not plan.currency_id:
                continue
            key = (line.product_id, max(1, plan.interval_count), plan.interval_unit,
                   plan.currency_id)
            price = line.unit_price if not line.discount else None
            if key in seen and seen[key] != price:
                seen[key] = None          # plans disagree: no price is the product's
            elif key not in seen:
                seen[key] = price
        for (variant_id, count, unit, currency_id), price in seen.items():
            if price is None:
                continue
            variant = await Variant.filter(id=variant_id).first()
            if variant is None:
                continue
            siblings = await Variant.filter(product=variant.product_id).count()
            own = variant_id if siblings > 1 else None
            existing = await Price.filter(product=variant.product_id, interval_count=count,
                                          interval_unit=unit, currency=currency_id).all()
            if any(p.variant_id == own for p in existing):
                continue
            await Price.create(product=variant.product_id, variant=own, interval_count=count,
                               interval_unit=unit, price=price, currency=currency_id)
        await get_model("SubscriptionLine").filter(price_set=False).update(price_set=True)
