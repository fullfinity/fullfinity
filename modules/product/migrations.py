# SPDX-License-Identifier: Apache-2.0
"""Product data migrations — hooks referenced by `data` ledger entries."""
import json
import logging

logger = logging.getLogger(__name__)


async def backfill_line_create_variant(env):
    """Seed each existing attribute line's `create_variant` from its attribute.

    The variant-creation mode moved from the global `ProductAttribute` (renamed to
    `default_create_variant`) onto the per-product `ProductTemplateAttributeLine`. The
    additive migration adds the line column with the field default ("Always"), which is
    wrong for lines whose attribute was Dynamic/Never — so on upgrade we carry each
    existing line's mode down from its attribute's (renamed) default. Replays AFTER the
    rename + the additive add, so both columns exist.

    Idempotent by construction: runs once per DB via the ledger id clock, before any user
    can re-customise a line, and a fresh DB simply has no rows to touch.
    """
    conn = env.conn

    # Guard fresh DBs / partial states: only run once both columns are present.
    cols = await conn.fetch(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE (table_name = 'producttemplateattributeline' AND column_name = 'create_variant') "
        "   OR (table_name = 'productattribute' AND column_name = 'default_create_variant')"
    )
    if len(cols) < 2:
        return

    result = await conn.execute(
        "UPDATE producttemplateattributeline ptal "
        "SET create_variant = pa.default_create_variant "
        "FROM productattribute pa "
        "WHERE ptal.attribute_id = pa.id"
    )
    logger.info("Backfilled ProductTemplateAttributeLine.create_variant from attribute default (%s)", result)


async def migrate_variant_cost(env):
    """`complex` hook for the retirement of ProductVariant.cost_extra.

    The per-variant "extra cost" delta model is gone: a variant now carries an ABSOLUTE
    `cost` (NULL = inherit the product's). Carry each variant's effective standard cost
    forward — `cost = product.cost_price + cost_extra` — but only where an extra was
    actually set, so variants that simply shared the product cost stay NULL (inherit) rather
    than being pinned. Then drop the `cost_extra` column (a `complex` hook does its own DDL —
    the framework does not auto-drop). Guarded + IF EXISTS, so it is a no-op on a fresh DB whose
    table was built without the column.
    """
    conn = env.conn
    has = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'productvariant' AND column_name = 'cost_extra'"
    )
    if not has:
        return

    # Storage note: the new `cost` and the old `cost_extra` are PLAIN Monetary (numeric column),
    # while the product's `cost_price` is company-scoped Monetary (a jsonb {company_id: amount}
    # map). So SQL arithmetic across them fails — read both, extract the product cost amount from
    # the jsonb (the primary/first company's value; the variant cost is a single figure), add the
    # numeric extra, and write a numeric `cost`. Only variants with a genuinely non-zero extra get
    # an explicit cost; the rest stay NULL (inherit the product cost).
    rows = await conn.fetch(
        "SELECT v.id AS vid, v.cost_extra AS extra, p.cost_price AS base "
        "FROM productvariant v JOIN product p ON v.product_id = p.id "
        "WHERE v.cost_extra IS NOT NULL AND v.cost_extra <> 0"
    )
    n = 0
    for r in rows:
        extra = float(r["extra"] or 0)
        if not extra:
            continue
        base = r["base"]
        if base is not None and not isinstance(base, dict):
            base = json.loads(base or "{}")
        base_amount = float(next(iter(base.values())) or 0) if base else 0.0
        await conn.execute("UPDATE productvariant SET cost = $1 WHERE id = $2",
                           base_amount + extra, r["vid"])
        n += 1
    await conn.execute("ALTER TABLE productvariant DROP COLUMN IF EXISTS cost_extra")
    logger.info("Migrated %s variant cost_extra values into absolute cost, dropped cost_extra", n)


async def drop_legacy_variant_combination_constraint(env):
    """Remove the short-lived UNIQUE (product, combination_signature) constraint.

    An earlier iteration enforced variant-combination uniqueness with a database constraint.
    That fought real data (historical duplicate/default variants) and the migration pipeline,
    so uniqueness is now enforced in code (`get_or_create_variant` resurrects the existing
    variant for a combination instead of inserting a duplicate) and `combination_signature` is
    kept only as an indexed lookup column. Drop the constraint if a DB still carries it — the
    schema sync also drops it once the model stops declaring it, but this makes recovery of an
    already-constrained database explicit and order-independent. Idempotent (IF EXISTS).
    """
    await env.conn.execute(
        "ALTER TABLE productvariant DROP CONSTRAINT IF EXISTS productvariant_product_combination_signature_uniq"
    )
    logger.info("Dropped legacy productvariant combination unique constraint (if present)")


async def product_tag_color_to_hex(env):
    """`complex` hook for ProductTag.color: INTEGER palette index -> VARCHAR hex.

    A tag colour is a swatch from the tag palette; it was stored as the swatch's POSITION
    and is now its hex, so the tag's own form can edit it with `ColorInput` like every other
    colour field. The engine helper carries the index -> hex map and the type guard.
    """
    from fullfinity.engine.migration_helpers import retype_palette_index_to_hex

    await retype_palette_index_to_hex(env, "ProductTag", "color")


async def non_stocked_products_are_services(env):
    """`data` hook: a product that does not track stock is a service.

    `supply_type` is new, and the additive migration gives every existing product its
    default, Goods. A product nobody tracks stock for is how a service was set up before
    the field existed — support hours, shipping, a subscription plan — and tax rules now
    read the field (an EU business buying a service is reverse-charged, buying goods is an
    intra-community supply), so left at Goods those would print the wrong legal mention.
    Stocked products are goods by definition and keep the default. Idempotent.
    """
    from fullfinity.engine.base import get_model

    await (
        get_model("Product")
        .filter(track_inventory=False, supply_type="Goods")
        .include_archived()
        .update(supply_type="Services")
    )


async def variant_cost_per_company(env):
    """`data` hook: a variant's `cost` became company-scoped and nullable (blank = inherit).

    The additive migration converts the shared numeric column to the per-company map,
    carrying every existing value under the shared ``"false"`` key — so each company still
    reads exactly the cost it read before, until it sets its own. Under the old storage a
    zero meant "not set, inherit the product's cost" (a blank Monetary read back as 0); now a
    zero is a real cost and blank is the inherit. So a carried-over zero is dropped, leaving
    the variant inheriting as it did.

    Guarded on the column being the map, and set-based, so it is a no-op on a fresh database
    and safe to replay.
    """
    conn = env.conn
    kind = await conn.fetchval(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name = 'productvariant' AND column_name = 'cost'"
    )
    if kind != "jsonb":
        return
    result = await conn.execute(
        "UPDATE productvariant SET cost = cost - 'false' "
        "WHERE jsonb_typeof(cost) = 'object' AND jsonb_typeof(cost -> 'false') = 'number' "
        "AND (cost ->> 'false')::numeric = 0"
    )
    logger.info("Variant costs: dropped carried-over zero costs so they inherit again (%s)", result)
