# SPDX-License-Identifier: Apache-2.0
"""Schema-ledger hooks for the promotions module (schema_changes.yaml)."""

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.db import invalidate_statement_cache, quote_identifier


async def _promotion_table(env):
    """Whichever table the promotion rows are in when THIS entry replays.

    Ledger entries are immutable and replay in id order, so an entry written before the
    Coupon -> Promotion split can still run on a database that has not reached the rename
    yet — where the rows are in `coupon` — and on one that has, where they are in
    `promotion`. Resolving through the model registry would answer with today's model
    name in both cases, which is wrong for the first. Ask the database instead.
    """
    for table in ("promotion", "coupon"):
        found = await env.conn.fetchval(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = $1",
            table,
        )
        if found:
            return table
    return None


async def buy_x_get_y_quantities_to_float(env):
    """`buy_quantity` / `get_quantity` became quantities instead of item counts.

    They were integers, which made the whole promotion unusable for anything not sold by
    the piece: "buy 2 kg, get 500 g" could not be written down, and a 0.5 kg line counted
    as nothing at all. Widening to a float is lossless — every stored count is already a
    whole number and stays exactly what it was.
    """
    table = await _promotion_table(env)
    if not table:
        return

    for column in ("buy_quantity", "get_quantity"):
        await env.conn.execute(
            f"ALTER TABLE {quote_identifier(table)} "
            f"ALTER COLUMN {quote_identifier(column)} TYPE double precision "
            f"USING ({quote_identifier(column)}::double precision)"
        )
    # A complex hook runs inside the upgrade transaction, where a plan invalidated by this
    # retype cannot be re-prepared on the fly — shed the cache now.
    await invalidate_statement_cache(env.conn)


# The gift-card columns that travelled on the old shared table, in the order the INSERT
# below reads them. Kept explicit rather than derived: this hook must keep meaning the
# same thing years from now, when the promotion model no longer has any of them.
_GIFT_CARD_COLUMNS = (
    "code", "name", "active", "state", "currency_id", "company_id",
    "date_start", "date_end", "created_date", "activated_date",
    "initial_balance", "current_balance",
    "purchaser_id", "recipient_id", "recipient_email", "recipient_message",
    "source_order_id", "source_line_id",
)


async def _table_exists(env, table):
    return bool(await env.conn.fetchval(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_name = $1",
        table,
    ))


async def _columns(env, table):
    rows = await env.conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = $1",
        table,
    )
    return {r["column_name"] for r in rows}


async def split_coupons_into_promotions_and_gift_cards(env):
    """Move the gift cards out of the promotion table into their own.

    One table used to hold two unrelated things, told apart by a `coupon_type` column —
    a discount RULE and a stored-value INSTRUMENT, with 29 of 41 columns null on any
    given row. The models are separate now, so the rows have to follow.

    **Ids are preserved.** Every gift card keeps the id it had, which is what makes the
    references survive: the transaction log, the order tenders, the POS tender and the
    POS line that sold the card all point at the same numbers afterwards. Only the table
    those numbers refer to changes.

    Idempotent: it does nothing once `coupon_type` is gone, and inserts nothing that is
    already there.
    """
    if not await _table_exists(env, "promotion") or not await _table_exists(env, "giftcard"):
        return

    promotion_columns = await _columns(env, "promotion")
    if "coupon_type" not in promotion_columns:
        return  # already split

    carried = [c for c in _GIFT_CARD_COLUMNS if c in promotion_columns]
    columns = ", ".join(f'"{c}"' for c in carried)

    await env.conn.execute(
        f"""
        INSERT INTO giftcard (id, {columns})
        SELECT id, {columns} FROM promotion
        WHERE coupon_type = 'Gift Card'
        ON CONFLICT (id) DO NOTHING
        """
    )

    # The new table inherits real ids, so its sequence has to start past them or the
    # next card created would collide with one that was carried over.
    await env.conn.execute(
        "SELECT setval(pg_get_serial_sequence('giftcard', 'id'), "
        "GREATEST((SELECT COALESCE(MAX(id), 0) FROM giftcard), 1))"
    )

    await env.conn.execute("DELETE FROM promotion WHERE coupon_type = 'Gift Card'")


async def backfill_gift_card_origin(env):
    """`data` id=26: a gift card now says where it came from (`GiftCard.source`), which the
    order, portal and quote use to name it. The column was added with the default, Issued;
    this sets the cards made before it: a store credit minted from loyalty points (its code
    carries the `LOY-` prefix redemption has always given it) and a card sold on an order.
    Cards sold at a register are set by the POS bridge's own entry. Idempotent; a no-op on a
    fresh database.
    """
    if not await env.conn.fetchval(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'giftcard' AND column_name = 'source'"
    ):
        return
    await env.conn.execute(
        "UPDATE giftcard SET source = 'Loyalty Redemption' "
        "WHERE code LIKE 'LOY-%' AND source IS DISTINCT FROM 'Loyalty Redemption'"
    )
    await env.conn.execute(
        "UPDATE giftcard SET source = 'Sold' "
        "WHERE source_order_id IS NOT NULL AND code NOT LIKE 'LOY-%' AND source IS DISTINCT FROM 'Sold'"
    )


async def move_loyalty_cards_to_commercial_entity(env):
    """`data` id=28: a loyalty card belongs to the commercial entity (Contact.commercial_entity)
    — a person under a company earns on, and spends from, the company's card. Cards were
    held per person until now, so a company's employees each built a balance of their own.

    Every existing movement first records who made it (`LoyaltyTransaction.contact`, new)
    as the card's holder, so nothing about the past is lost. Then each active card held by
    a person under a company moves to that company: onto the company's own card on the same
    programme when there is one (its movements move, and the emptied card is archived), or
    by re-pointing the card itself. Idempotent; a no-op on a fresh database.
    """
    Card = get_model("LoyaltyCard")
    Transaction = get_model("LoyaltyTransaction")
    Contact = get_model("Contact")
    with elevate():
        cards = await Card.filter(active=True).order_by("id ASC").all()
        for card in cards:
            unattributed = await Transaction.filter(card=card.id, contact=None).all()
            if unattributed:
                await Transaction.update(unattributed, contact=card.contact_id)
        tops = await Contact.commercial_entity_ids([card.contact_id for card in cards])
        for card in cards:
            top_id = tops.get(card.contact_id)
            if not top_id or top_id == card.contact_id:
                continue
            target = await Card.filter(contact=top_id, program=card.program_id, active=True).first()
            if target:
                moving = await Transaction.filter(card=card.id).all()
                if moving:
                    await Transaction.update(moving, card=target.id)
                await card.update(active=False)
            else:
                await card.update(contact=top_id)
