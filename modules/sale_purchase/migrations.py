# SPDX-License-Identifier: Apache-2.0
"""Sale-Purchase data migrations — hooks referenced by the module's schema-change ledger.

Each hook takes ``env``, is idempotent, and is a no-op where it does not apply, so it
replays safely once per database via the id clock.
"""

import logging

from fullfinity.engine.base import get_model

logger = logging.getLogger(__name__)


async def move_dropship_from_route_to_procurement(env):
    """Carry the dropship selection off `route` and onto `procurement`.

    Dropship used to be chosen as a Route on a sale line (or on the product's routes). It
    is a way of SOURCING a line — the vendor ships it straight to the customer — so it now
    sits beside To Stock and On Demand, where it cannot contradict them.

    Detection still falls back to the old route marker so an un-migrated database keeps
    working; this moves the data across so the fallback becomes dead weight rather than
    load-bearing. Idempotent: it only writes lines whose procurement is still unset.
    """
    conn = env.conn

    row = await conn.fetchrow("SELECT id FROM route WHERE code = 'DROPSHIP' LIMIT 1")
    if not row:
        return  # sale_purchase seeds it; nothing to carry if it is absent
    dropship_id = row["id"]

    # Lines that named the dropship route directly.
    by_line = await conn.execute(
        "UPDATE saleorderline SET procurement = 'Dropship' "
        "WHERE route_id = $1 AND (procurement IS NULL OR procurement = '')",
        dropship_id,
    )

    # Lines whose PRODUCT carried the dropship route. Left at the line level rather than
    # rewritten onto the product: the product may carry other supply routes that still
    # mean something, and the line is where the decision took effect.
    by_product = await conn.execute(
        """
        UPDATE saleorderline SET procurement = 'Dropship'
        WHERE (procurement IS NULL OR procurement = '')
          AND product_variant_id IN (
              SELECT pv.id FROM productvariant pv
              JOIN fkproductroute fpr ON fpr.product_id = pv.product_id
              WHERE fpr.route_id = $1
          )
        """,
        dropship_id,
    )
    logger.info(
        "Dropship moved from route to procurement (by line: %s, by product: %s)",
        by_line, by_product,
    )


async def stop_auto_confirming_dropship_purchases(env):
    """Hand the dropship commitment back to the buyer on databases that already exist.

    The dropship route step shipped with Auto-Confirm on, and the seed carried no
    `apply_once`, so every upgrade rewrote it — a business that turned it off silently
    got it back. The seed is now create-if-absent, which fixes that going forward but
    would also freeze existing databases on the old value, since `apply_once` skips a
    record that is already there.

    So the change is carried across once, here. A `true` in an existing database is
    indistinguishable from the one the old seed forced on it every upgrade, so it is
    treated as the seed's rather than a choice; from now on the setting is the user's and
    nothing overwrites it. Idempotent — it only touches a row still set to true.
    """
    conn = env.conn

    updated = await conn.execute(
        "UPDATE routestep SET auto_confirm = false "
        "WHERE identifier = 'dropship_route_step' AND auto_confirm = true"
    )
    if updated and updated != "UPDATE 0":
        logger.info("Dropship purchase orders now wait for the buyer to confirm them.")


async def retire_the_dropship_route(env):
    """Remove the Dropship route, carrying everything it still meant somewhere real.

    Dropship was never a route. Its step declared an action no module ever executed, so
    the route machinery walked past it; the route existed to be a lookup marker and to
    hold one boolean. What it DID do was appear in the product form's Supply Method
    picker beside Buy and Manufacture, where ticking it silently overrode the Procurement
    field next to it — the contradiction that moving dropship onto Procurement was meant
    to end.

    Three things move before the rows go, in this order:

      1. Auto-Confirm -> `purchase_dropship_auto_confirm`, per company. The flag is a
         single global row and the setting is company-scoped, so a `true` is written for
         every company; `false` is the field's own default and is left unstored.
      2. Products carrying the route -> `procurement_trigger = 'Dropship'`. That is what
         the route MEANT for them, and `_is_dropship_line` no longer consults routes, so
         a product left behind would quietly stop being dropshipped. Only products whose
         Procurement is still at the default are rewritten — one that already says
         something else was the contradiction, and Procurement is the field that wins now.
    A step left on the removed `Dropship` action is not this hook's business: the action
    belongs to RouteStep, so its removal is carried by a rename-choice entry in the
    inventory ledger (Dropship -> Pull). Either replay order is safe — this deletes by
    route, not by action.

    Idempotent throughout: every step is keyed on rows that this hook then removes, so a
    re-run and a fresh install both find nothing to do.
    """
    conn = env.conn

    row = await conn.fetchrow("SELECT id FROM route WHERE code = 'DROPSHIP' LIMIT 1")
    if not row:
        return  # fresh install, or already retired
    dropship_id = row["id"]

    # 1. Carry Auto-Confirm into the setting, for every company.
    auto_confirm = await conn.fetchval(
        "SELECT bool_or(auto_confirm) FROM routestep WHERE route_id = $1", dropship_id
    )
    if auto_confirm:
        CompanyConfig = get_model("CompanyConfig")
        company_ids = [r["id"] for r in await conn.fetch("SELECT id FROM company")]
        for company_id in company_ids:
            existing = await CompanyConfig.get_value(
                "purchase_dropship_auto_confirm", company_id
            )
            if existing is None:
                await CompanyConfig.set_value(
                    "purchase_dropship_auto_confirm", True, company_id
                )
        logger.info(
            "Dropship auto-confirm carried onto %s compan%s.",
            len(company_ids), "y" if len(company_ids) == 1 else "ies",
        )

    # 2. Products that were dropshipped BY the route now say so in Procurement.
    carried = await conn.execute(
        """
        UPDATE product SET procurement_trigger = 'Dropship'
        WHERE procurement_trigger IS DISTINCT FROM 'Dropship'
          AND (procurement_trigger IS NULL OR procurement_trigger = 'To Stock')
          AND id IN (SELECT product_id FROM fkproductroute WHERE route_id = $1)
        """,
        dropship_id,
    )
    await conn.execute("DELETE FROM fkproductroute WHERE route_id = $1", dropship_id)

    # The route itself. `is_system` blocks deletion through the ORM by design, so the rows
    # go at the SQL level — this is the sanctioned teardown that flag exists to survive.
    await conn.execute("DELETE FROM routestep WHERE route_id = $1", dropship_id)
    await conn.execute("DELETE FROM route WHERE id = $1", dropship_id)
    logger.info("Dropship route retired (products carried onto Procurement: %s).", carried)


async def assign_purchases_to_the_sales_they_serve(env):
    """`data` hook: a purchase raised for a sale order becomes the supply ASSIGNED to it.

    Receiving such a purchase used to release the sale order's deliveries by following the
    document links (purchase order → sale order). That release now follows the supply
    assignment procurement writes, so a purchase still open from before has none and its
    goods would go to whoever is first in line instead of the order that bought them. Each
    open purchase line is assigned to the sale order's waiting demand for its product, up to
    what it still has to bring in. Idempotent: a demand that already has one is left alone.
    """
    PurchaseOrder = get_model("PurchaseOrder")
    TransferPlan = get_model("TransferPlan")
    SupplyAssignment = get_model("SupplyAssignment")
    orders = await PurchaseOrder.filter(
        sale_order__isnotnull=True, state__in=["RFQ", "Sent", "Purchase Order"],
    ).prefetch_related("lines").all()
    for order in orders:
        for line in order.lines or []:
            if line.display_type != "Product" or not line.product_variant_id:
                continue
            probe = await SupplyAssignment.new({"supply_purchase_line": line.id,
                                                "product_variant": line.product_variant_id})
            plans = await TransferPlan.filter(
                TransferPlan.allocation_demand_q(), sale_line__order=order.sale_order_id,
                product_variant=line.product_variant_id,
            ).all()
            await SupplyAssignment.adopt(plans, await probe._incoming_quantity(), supply_purchase_line=line.id)
