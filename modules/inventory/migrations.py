# SPDX-License-Identifier: Apache-2.0
"""Inventory data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml).

Pure data passes (not tied to a schema change): each runs once per DB via the id clock and
is written to be a no-op where it doesn't apply. See MIGRATION_UPGRADE_DESIGN.md.
"""
import logging

from fullfinity.engine.base import Sum
from fullfinity.engine.context import get_model
from fullfinity.engine.Q import Q

logger = logging.getLogger(__name__)


async def migrate_variant_average_cost(env):
    """`complex` hook for the retirement of Product.average_cost.

    AVCO is now maintained PER VARIANT (ProductVariant.average_cost) because a product's
    variants can be received at different prices — one product-level blend was wrong. Recompute
    each variant's maintained average from its OWN valuation layers (Σ total_cost / Σ quantity),
    which is the correct per-variant value, then drop the product-level column (a `complex` hook
    does its own DDL). The old product blend is intentionally NOT copied down — it was the bug.
    Guarded + IF EXISTS → no-op on a fresh DB built without the product column.
    """
    # There is no maintained average-cost field anymore — Average cost is derived from a
    # variant's CostLayers on read (like FIFO). So this simply drops the retired product-level
    # column (and the short-lived per-variant column, if a partial upgrade added it); nothing to
    # carry, because the layers already hold the truth. IF EXISTS → no-op on a fresh DB.
    conn = env.conn
    await conn.execute("ALTER TABLE product DROP COLUMN IF EXISTS average_cost")
    await conn.execute("ALTER TABLE productvariant DROP COLUMN IF EXISTS average_cost")
    logger.info("Dropped retired average_cost columns (product + productvariant)")


async def backfill_reservation_flags(env):
    """Re-derive Transfer.is_fully_reserved on outstanding transfers.

    ``is_fully_reserved`` is a stored gate for the Reserve button (a view ``visible:``
    Q-expression needs a stored column). It was introduced after transfers already
    existed, and the additive migration backfilled every pre-existing row to the field's
    default (False) — so already-reserved pickings created before the flag kept the
    Reserve button on screen (and, before the alert was made live-computed, a false
    "Insufficient stock" warning). This one-time pass recomputes the flag from each
    transfer's live plan/line data by re-running ``_check_availability`` — the same code
    that maintains it going forward.

    Scoped to outstanding states (Draft/Done/Cancelled don't show the button or alert and
    keep the harmless default). Idempotent: a second run recomputes identical values. A
    no-op on a fresh DB with no such transfers (confirm sets the flag correctly there).
    """
    Transfer = get_model("Transfer")

    transfers = await Transfer.filter(state__in=["Waiting", "Ready", "In Progress"]).all()
    fixed = 0
    for transfer in transfers:
        before_flag, before_state = transfer.is_fully_reserved, transfer.state
        await transfer._check_availability()
        if transfer.is_fully_reserved != before_flag or transfer.state != before_state:
            await transfer.save()
            fixed += 1

    if fixed:
        logger.info("Backfilled is_fully_reserved on %d outstanding transfer(s)", fixed)


async def migrate_backorder_policy(env):
    """Map the retired ``TransferType.create_backorder`` boolean onto the new
    ``backorder_policy`` selection (Ask / Always / Never).

    The single on/off flag (plus a redundant global "Allow Backorders" setting) was
    replaced by one per-type policy. This runs during replay *before* the paired
    ``delete`` entry drops ``create_backorder``, so both columns still exist here.

    Mapping: ``False`` → ``Never`` (an explicit opt-out — dropship, internal moves);
    ``True`` → ``Ask`` (the new default: prompt the user), which is also what a fresh
    install gets, so upgraded and new DBs behave identically.

    Guarded and idempotent: a no-op once ``create_backorder`` is gone (fresh DBs, or a
    second run after the delete replayed).
    """
    definition = env.model_registry.get("TransferType")
    if definition is None:
        return  # inventory not installed in this DB
    table = definition["_table_name"]
    conn = env.conn

    has_old = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = $1 AND column_name = 'create_backorder'",
        table,
    )
    if not has_old:
        return  # already migrated / dropped

    from fullfinity.engine.db import quote_identifier

    tbl = quote_identifier(table)
    await conn.execute(
        f"UPDATE {tbl} SET backorder_policy = "
        f"CASE WHEN create_backorder THEN 'Ask' ELSE 'Never' END"
    )
    logger.info("Migrated TransferType.create_backorder → backorder_policy")


async def relink_derived_transfer_plans(env):
    """Re-attach backorder and return transfers to the document line that raised them.

    A transfer derived from another — a backorder carrying the undelivered balance, a
    return sending part of it back — is the SAME demand as the transfer it split off,
    so its plans (and the moves they explode into) must keep pointing at the sale /
    purchase line or manufacturing order behind it. They were created without those
    links, which made the follow-up shipment invisible to its own document: the order
    counted only the first transfer, its delivered/received quantity stopped at the
    partial figure, and a later quantity change could not reach the open demand.

    Creation now carries the links (`demand_link_vals`); this repairs the rows already
    written. Each derived plan/line takes the link of the source plan for the same
    product — skipped where the source has several plans for that product, since the
    split is then ambiguous and a wrong link is worse than a missing one. Re-saving a
    repaired line on an already-validated transfer replays the document sync, so a
    delivered/received figure that stalled catches up.

    Idempotent (a second run finds nothing missing) and a no-op on a DB with no derived
    transfers or no document bridges installed.
    """

    Transfer = get_model("Transfer")
    TransferPlan = get_model("TransferPlan")
    TransferLine = get_model("TransferLine")

    derived = await Transfer.filter(
        Q(backorder_of__isnotnull=True) | Q(return_transfer__isnotnull=True)
    ).all()

    repaired_plans = 0
    repaired_lines = 0
    for transfer in derived:
        source_id = transfer.backorder_of_id or transfer.return_transfer_id
        if not source_id:
            continue

        # Index the source demand by product; a product with two plans on the source is
        # ambiguous (which one does the remainder belong to?) and is left alone.
        source_by_variant = {}
        for source_plan in await TransferPlan.filter(transfer=source_id).all():
            source_by_variant.setdefault(source_plan.product_variant_id, []).append(source_plan)

        for plan in await TransferPlan.filter(transfer=transfer.id).all():
            candidates = source_by_variant.get(plan.product_variant_id) or []
            if len(candidates) != 1:
                continue
            source_vals = await candidates[0].demand_link_vals()
            missing = {k: v for k, v in source_vals.items() if k not in await plan.demand_link_vals()}
            if missing:
                await plan.update(**missing)
                repaired_plans += 1

        # The moves carry the same links (they inherit them from their plan at create
        # time), so repair them from the now-correct plan.
        for line in await TransferLine.filter(transfer=transfer.id).all():
            await line.fetch_related("transfer_plan")
            if not line.transfer_plan:
                continue
            plan_vals = await line.transfer_plan.demand_link_vals()
            missing = {k: v for k, v in plan_vals.items() if k not in await line.demand_link_vals()}
            if not missing:
                continue
            await line.update(**missing)
            repaired_lines += 1
            if transfer.state == "Done":
                # Re-write the done quantity (same value) on a freshly-read line: that is
                # the write the document bridges listen to, so the order's delivered /
                # received figure now takes this shipment into account.
                fresh = await TransferLine.filter(id=line.id).first()
                if fresh:
                    await fresh.update(done_qty=fresh.done_qty)

    if repaired_plans or repaired_lines:
        logger.info(
            "Relinked %d derived transfer plan(s) and %d move(s) to their source document",
            repaired_plans,
            repaired_lines,
        )


async def settle_transfer_type_reservation_policy(env):
    """Pin existing transfer types to the behaviour they have always had: Partial.

    `TransferType.reservation_policy` shipped as a setting that nothing consumed on the
    main path — Strict and Partial both reserved whatever was available and both let the
    transfer be completed short. Every row therefore carries whichever value happened to
    be the default (Strict), chosen by nobody.

    Now that Strict genuinely blocks completion until every line is reserved, leaving those
    rows as-is would silently make partial deliveries and short manufacturing consumption
    impossible on upgrade — a behaviour change no one asked for. So every row still sitting
    on the old default is moved to Partial, which is exactly what it did yesterday. Types
    already set to None (receipts, dropship) are left alone, and Strict remains available as
    a deliberate choice made from here on.

    Runs once per DB via the ledger's id clock (that ordering is what keeps it from
    re-flattening a Strict a user picks later).
    """
    TransferType = get_model("TransferType")

    stale = await TransferType.filter(reservation_policy="Strict").all()
    if not stale:
        return

    await TransferType.update(stale, reservation_policy="Partial")
    logger.info(
        "Moved %d transfer type(s) from the inert Strict default to Partial "
        "(their pre-enforcement behaviour)",
        len(stale),
    )


async def migrate_wave_schedule_timing(env):
    """Carry a wave schedule's retired timing fields onto `release_time` + the weekday flags.

    A wave used to be described by four fields — `cutoff_hour`, `cutoff_minute`,
    `process_delay_minutes` and a `weekdays` JSON list of Python weekday numbers — where
    the only thing any of them fed was one value: the moment the wave releases
    (`cutoff + delay`). Nothing read the "cutoff" as a cutoff; inclusion has always been
    decided by a transfer being Ready. The four are replaced by the one clock the model
    actually has, `release_time` ("HH:MM"), and one Boolean per day.

    So the release moment is preserved exactly: `release_time = cutoff + delay`, carried
    modulo 24h (the old arithmetic built `time(hour=…, minute=cutoff+delay)` and simply
    crashed once that sum passed 59, so any schedule that survived to be read had a sum in
    range — but the wrap is applied anyway rather than trusting that). `weekdays` maps
    number-by-number onto the flags, with an empty/absent list falling back to Mon–Fri,
    which is what the old default was.

    Runs during replay *before* the paired `delete` entries drop the old columns, so both
    generations exist here. Guarded and idempotent: a no-op once `cutoff_hour` is gone
    (fresh DBs, or a second run after the deletes replayed).
    """
    definition = env.model_registry.get("WaveSchedule")
    if definition is None:
        return  # inventory not installed in this DB
    table = definition["_table_name"]
    conn = env.conn

    has_old = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = $1 AND column_name = 'cutoff_hour'",
        table,
    )
    if not has_old:
        return  # already migrated / dropped

    from fullfinity.engine.db import quote_identifier

    tbl = quote_identifier(table)
    rows = await conn.fetch(
        f"SELECT id, cutoff_hour, cutoff_minute, process_delay_minutes, weekdays FROM {tbl}"
    )

    # Python weekday number (Monday=0) -> the column that switches that day on.
    weekday_columns = (
        "runs_monday",
        "runs_tuesday",
        "runs_wednesday",
        "runs_thursday",
        "runs_friday",
        "runs_saturday",
        "runs_sunday",
    )

    for row in rows:
        total_minutes = (
            (row["cutoff_hour"] or 0) * 60
            + (row["cutoff_minute"] or 0)
            + (row["process_delay_minutes"] or 0)
        ) % (24 * 60)
        release_time = f"{total_minutes // 60:02d}:{total_minutes % 60:02d}"

        raw_weekdays = row["weekdays"]
        if isinstance(raw_weekdays, str):
            import json

            try:
                raw_weekdays = json.loads(raw_weekdays)
            except ValueError:
                raw_weekdays = None
        if not raw_weekdays:
            raw_weekdays = [0, 1, 2, 3, 4]  # the old default: Mon–Fri
        enabled = {number for number in raw_weekdays if isinstance(number, int) and 0 <= number <= 6}

        assignments = ", ".join(
            f"{column} = {'TRUE' if number in enabled else 'FALSE'}"
            for number, column in enumerate(weekday_columns)
        )
        await conn.execute(
            f"UPDATE {tbl} SET release_time = $1, {assignments} WHERE id = $2",
            release_time,
            row["id"],
        )

    logger.info(
        "Migrated %d wave schedule(s) from cutoff/delay/weekdays onto release_time + day flags",
        len(rows),
    )


async def release_transfers_from_cancelled_batches(env):
    """Retired: intentionally a no-op.

    Cancelling a batch used to keep its transfer links while nothing consulted them, which
    became a hard block once the Add-Transfer picker started excluding transfers already in
    a batch — the work could then be put in no batch at all. The first fix deleted those
    links on cancel, and this pass deleted the ones already written.

    Deleting them was the wrong half of the fix. Releasing a transfer and remembering that a
    batch once held it are different things: every "is this available" test now asks for a
    LIVE batch rather than any batch, which releases the work *without* erasing the record.
    A cancelled batch keeps its transfers and its (cancelled) pick lines, so it can still be
    opened and read — the whole point of cancelling rather than deleting.

    The ledger is append-only and this entry has shipped, so it stays and keeps its id in
    the replay clock. Its body is empty because running it now would destroy exactly the
    history the current design preserves.
    """
    return


async def retire_product_packaging_menu(env):
    """Drop the standalone `Product Packaging` menu from under Inventory → Products.

    Packaging belongs to the product that has it and is edited on the product's own
    Packaging tab; the flat cross-product list survives as a link in Inventory → Setup,
    which is where reviewing pack barcodes across products belongs. Removing the record
    from the seed YAML only stops NEW installs creating it, so the menu already written
    on existing databases is deleted here.

    A no-op where the menu was never created (a fresh install, or a database that had
    Packaging switched off).
    """
    UiMenu = get_model("UiMenu")
    menu = await UiMenu.filter(identifier="inventory_product_packaging_menu").first()
    if not menu:
        return
    await menu.delete()
    logger.info("Retired the Product Packaging menu (now a link in Inventory → Setup)")


async def clear_kit_procurement_trigger(env):
    """Reset the Procurement setting on kit products to "To Stock".

    A kit is a phantom: it is never stocked, bought or manufactured — it explodes into its
    components at delivery, and each of those is supplied on its own Procurement setting.
    The setting is therefore hidden on a kit's form, which would leave any demand-driven
    value already stored invisible AND live: deactivate the Kit BoM later and the product
    silently starts procuring itself on demand, against a Supply route nobody has reviewed.

    Idempotent — only kits still holding a non-default value are touched.

    Kept even though the kit-line cleanup that superseded it lives in `sale_inventory`
    (ledger id 3 there, on the ORDER LINE): this hook is a different pass, on the PRODUCT,
    and databases have already run it under inventory ledger id 40. An applied id can never
    be withdrawn — the replay clock is a high-water mark, so a database that recorded 40
    and then met code shipping only up to 39 reads as a DOWNGRADE and refuses to upgrade at
    all. That is what removing this cost, and why the entry stays.
    """
    conn = env.conn
    result = await conn.execute(
        "UPDATE product SET procurement_trigger = 'To Stock' "
        "WHERE is_kit = TRUE AND procurement_trigger IS DISTINCT FROM 'To Stock'"
    )
    logger.info("Kit products reset to 'To Stock' procurement (%s)", result)


async def rebuild_cost_layer_pools(env):
    """Make `CostLayer.remaining_qty` mean "still on hand" in every cost pool.

    It used to be depleted only when the costing method was FIFO, so under Standard and
    Average every receipt kept its full quantity open forever — the pool read as "everything
    ever received" rather than "what is still on the shelf". Nothing consumed it while the
    method stayed put, which is why it went unnoticed; switching a category to FIFO then
    started drawing cost from receipts that were long gone, and reported the cost of the next
    unit out as the price of the very first receipt the product ever had.

    Depletion is now unconditional (`CostLayer._deplete_pool`), so the pool has to be made
    true before anything relies on it.

    Keyed on the DAMAGE, not on the current costing method: a pool is wrong exactly when its
    open quantity disagrees with the net quantity its own layers report, and that is true
    whatever the category says today. Keying on the method instead would have missed the
    databases this matters most for — the ones where somebody already flipped a category to
    FIFO and is living with the corrupted pool. A pool that already agrees is left alone, so
    a genuine FIFO consumption history is never overwritten by a reconstruction.

    Each damaged pool is re-opened against its MOST RECENT receipts, which is what
    first-in-first-out consumption would have left behind. Value is untouched — no layer's
    cost changes, no layer is created or deleted — so there is nothing to post. Idempotent:
    a second run finds every pool in agreement and does nothing.
    """
    CostLayer = get_model("CostLayer")
    tolerance = 1e-6

    # One grouped pass to find the damaged pools, so a healthy database loads no layers.
    pools = (
        await CostLayer.filter()
        .order_by()
        .annotate(net=Sum("quantity"), open_qty=Sum("remaining_qty"))
        .group_by("product_variant__id", "location__id", "lot__id")
        .all()
    )
    damaged = {}
    for row in pools:
        net = float(row.get("net") or 0.0)
        open_qty = float(row.get("open_qty") or 0.0)
        if abs(open_qty - max(0.0, net)) <= tolerance:
            continue
        damaged.setdefault(row["product_variant__id"], []).append(
            (row["location__id"], row["lot__id"], max(0.0, net))
        )
    if not damaged:
        return

    fixed = 0
    for variant_id, keys in damaged.items():
        layers = (
            await CostLayer.filter(product_variant=variant_id)
            .prefetch_related("location", "lot")
            .order_by("valuation_date ASC", "id ASC")
            .all()
        )
        by_key = {}
        for layer in layers:
            key = (
                layer.location.id if layer.location else None,
                layer.lot.id if layer.lot else None,
            )
            by_key.setdefault(key, []).append(layer)

        for location_id, lot_id, on_hand in keys:
            pool = by_key.get((location_id, lot_id), [])
            unassigned = on_hand

            # Newest first: what FIFO consumption leaves open is the most recent stock.
            for layer in sorted(
                (layer for layer in pool if layer.quantity > 0),
                key=lambda layer: (layer.valuation_date, layer.id),
                reverse=True,
            ):
                keep = round(min(layer.quantity, unassigned), 4)
                unassigned = round(unassigned - keep, 4)
                if layer.remaining_qty != keep:
                    await CostLayer.write_remaining(layer, keep)
                    fixed += 1

            # An issue, or a value-only adjustment, is never open.
            for layer in pool:
                if layer.quantity <= 0 and layer.remaining_qty != 0:
                    await CostLayer.write_remaining(layer, 0)
                    fixed += 1

    logger.info("Rebuilt remaining quantity on %s cost layers across damaged pools", fixed)


async def stamp_currency_on_external_ledger_entries(env):
    """Give every stock-ledger entry the currency its cost is held in.

    A customer or vendor location belongs to no company, and the ledger took an entry's
    currency from its location's company — so the counterpart entry of every receipt and
    delivery was written with a cost and no currency, and rendered it as a bare number. New
    entries now take the move's currency there (`StockLedger.create_entry`); this gives the
    existing ones the same answer.

    The move's currency first, since that is what the entry's cost was copied from. An entry
    with no move (a manual one at a company-less location) takes the oldest company's, which
    is what an unattributed amount means everywhere else. Raw SQL with literal table names:
    this must keep meaning the same thing after the models move on. Idempotent — it only
    touches entries still without a currency.
    """
    from_moves = await env.conn.execute(
        "UPDATE stockledger AS l SET currency_id = m.currency_id "
        "FROM transfermove AS m "
        "WHERE l.currency_id IS NULL AND l.transfer_move_id = m.id AND m.currency_id IS NOT NULL"
    )
    from_company = await env.conn.execute(
        "UPDATE stockledger SET currency_id = ("
        "  SELECT currency_id FROM company WHERE currency_id IS NOT NULL ORDER BY id LIMIT 1"
        ") WHERE currency_id IS NULL"
    )
    logger.info("Stamped a currency on stock-ledger entries: %s / %s", from_moves, from_company)


async def seed_cost_layer_remaining_value(env):
    """Give every open cost layer the value of what it still holds.

    `CostLayer.remaining_value` is new: the value of `remaining_qty`, drawn down with it, so
    a value adjustment folded into a receipt leaves with its units and a layer consumed
    piecemeal releases its last cent with its last unit. The column arrives at 0, which for
    an open layer would make its remaining stock leave at no cost at all. Before this
    change an open layer's value was, by construction, its remaining quantity at its own
    unit cost — so that is what it is seeded with. Value-only layers recorded before the
    change are left where they are: there is no record of which receipt they belonged to.

    Raw SQL with literal table names, so it keeps meaning the same thing after the model
    moves on. Idempotent — it only fills layers that are open and still hold nothing.
    """
    result = await env.conn.execute(
        "UPDATE costlayer SET remaining_value = ROUND((remaining_qty * unit_cost)::numeric, 2) "
        "WHERE remaining_qty > 0 AND COALESCE(remaining_value, 0) = 0"
    )
    logger.info("Seeded the remaining value of open cost layers (%s)", result)


async def number_unnamed_scrap_orders(env):
    """Give every scrap order still called "New" a real reference.

    The reference used to be computed from the row's id while the record was being created —
    before it had one — so every scrap order ever made was stored as "New". It is now taken
    from `scrap_order_sequence` (`SCRAP-<year>-00001`). The rows already written are numbered
    here in the order they were made, by the year they were made in, continuing after any
    number that year already holds — so the next scrap order created picks up after them.

    Idempotent: only rows without a reference of the series' shape are touched.
    """
    conn = env.conn
    rows = await conn.fetch(
        "SELECT id, EXTRACT(YEAR FROM COALESCE(created_date, scrap_date, now()))::int AS year "
        "FROM scraporder WHERE name IS NULL OR name NOT LIKE 'SCRAP-%' ORDER BY id"
    )
    taken = {}
    for row in rows:
        prefix = f"SCRAP-{row['year']}-"
        if prefix not in taken:
            taken[prefix] = await conn.fetchval(
                "SELECT COALESCE(MAX(substring(name FROM length($1) + 1)::int), 0) FROM scraporder "
                "WHERE name LIKE $1 || '%' AND substring(name FROM length($1) + 1) ~ '^[0-9]+$'",
                prefix,
            )
        taken[prefix] += 1
        await conn.execute(
            "UPDATE scraporder SET name = $1 WHERE id = $2", f"{prefix}{taken[prefix]:05d}", row["id"]
        )
    logger.info("Numbered %s scrap order(s) that were called \"New\"", len(rows))  # i18n: diagnostic


async def label_movements_in_stock_units(env):
    """Label every recorded movement with the unit its quantity is actually in.

    A movement's quantity has always been in the product's stock unit, but the unit stamped
    beside it was whatever the caller worked in — the transfer line's, the scrap order's, the
    count line's. So a pick of one Dozen was recorded as "12 Dozen", and its cost layers and
    stock ledger entries, which copy the movement's unit, said the same. Only the label was
    wrong: quantities, values and stock levels were all in stock units. This relabels the
    movements, their cost layers and their ledger entries with the product's stock unit.

    Raw SQL with literal table names, so it keeps meaning the same thing after the model
    moves on. Idempotent — only rows whose unit differs from their product's are touched.
    """
    conn = env.conn
    moves = await conn.execute(
        "UPDATE transfermove m SET uom_id = p.uom_id FROM productvariant v JOIN product p ON p.id = v.product_id "
        "WHERE m.product_variant_id = v.id AND p.uom_id IS NOT NULL AND m.uom_id IS DISTINCT FROM p.uom_id"
    )
    layers = await conn.execute(
        "UPDATE costlayer c SET uom_id = p.uom_id FROM productvariant v JOIN product p ON p.id = v.product_id "
        "WHERE c.product_variant_id = v.id AND p.uom_id IS NOT NULL AND c.uom_id IS NOT NULL "
        "AND c.uom_id <> p.uom_id"
    )
    ledger = await conn.execute(
        "UPDATE stockledger s SET uom_id = p.uom_id FROM product p "
        "WHERE s.product_id = p.id AND p.uom_id IS NOT NULL AND s.uom_id IS NOT NULL "
        "AND s.uom_id <> p.uom_id"
    )
    logger.info("Relabelled movements in stock units: moves %s, layers %s, ledger %s", moves, layers, ledger)


async def drop_waiting_operation_rows(env):
    """`data` id=62: an open transfer that reserves keeps operation rows only for stock held.

    A row on such a transfer used to exist for every unit of demand, held or not, so a
    shortfall showed as a second row of the same product reading "0/…". The demand row now
    reports it ("1.83/2 Dozens") and Reserve Stock gives rows to what it holds, so those
    placeholders are removed: rows on an open delivery or internal transfer (not a receipt,
    not a return coming in, not a type that reserves nothing) with no live reservation and
    nothing picked. Their demand stays on its plan, untouched. A row a quality check names
    is left alone. Idempotent; a no-op where no such row exists.
    """
    has_quality = await env.conn.fetchval("SELECT to_regclass('qualitycheck') IS NOT NULL")
    quality_clause = (
        "AND NOT EXISTS (SELECT 1 FROM qualitycheck q WHERE q.transfer_line_id = l.id)"
        if has_quality else ""
    )
    deleted = await env.conn.fetch(
        f"""
        DELETE FROM transferline AS l
         USING transfer AS t, transfertype AS tt
         WHERE l.transfer_id = t.id
           AND tt.id = t.transfer_type_id
           AND t.state IN ('Waiting', 'Ready', 'In Progress')
           AND tt.move_type <> 'Receipt'
           AND COALESCE(tt.reservation_policy, 'Strict') <> 'None'
           AND (
                NOT COALESCE(t.is_return, false)
                OR EXISTS (
                    SELECT 1 FROM location src
                     WHERE src.id = t.source_location_id
                       AND src.location_type IN ('Storage', 'Group', 'Transit')
                )
           )
           AND l.transfer_plan_id IS NOT NULL
           AND COALESCE(l.done_qty, 0) = 0
           AND NOT EXISTS (
                SELECT 1 FROM stockreservation r
                 WHERE r.id = l.reservation_id
                   AND r.state IN ('Reserved', 'Partially Consumed')
           )
           {quality_clause}
        RETURNING l.id
        """
    )
    if deleted:
        logger.info("Removed %d operation rows that held no stock", len(deleted))


async def restate_allocation_in_stock_units(env):
    """Recalculate every demand row's Allocation figures in the product's own unit.

    Wanted, Reserved, Incoming and Short were stored in the unit each order was taken in, so
    an order in Dozens read "0.17 Dozens" for 2 units and a product's group total added
    dozens to units. They are now in the stock unit; this restates the rows already stored.
    Through the model's own calculation (`recompute`), page by page. Idempotent: a second
    run computes the same values.
    """
    TransferPlan = get_model("TransferPlan")
    ids = await TransferPlan.filter().include_archived().order_by("id ASC").values_list("id", flat=True).all()
    fields = ("allocation_wanted", "allocation_held", "allocation_incoming", "allocation_short",
              "allocation_status")
    for start in range(0, len(ids), 500):
        page = await TransferPlan.filter(id__in=ids[start:start + 500]).include_archived().all()
        await TransferPlan.recompute(page, *fields)
    logger.info("Restated the Allocation figures of %d demand row(s) in stock units", len(ids))


async def place_count_lines_in_their_location(env):
    """`data` id=65: every count line says which bin it counted.

    A count line now carries its own location, so one count can cover several bins (a cycle
    count, or a location with bins under it). Lines written before that counted the count's
    own location, so they take it. Idempotent; touches only lines with none.
    """
    updated = await env.conn.fetch(
        """
        UPDATE inventorycountline AS l
           SET location_id = c.location_id
          FROM inventorycount AS c
         WHERE l.inventory_count_id = c.id
           AND l.location_id IS NULL
        RETURNING l.id
        """
    )
    if updated:
        logger.info("Placed %d count line(s) in their count's location.", len(updated))
