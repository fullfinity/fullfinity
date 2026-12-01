# SPDX-License-Identifier: Apache-2.0
"""Data migrations for the rental module (replayed once per database by `-u all`)."""

import logging

from fullfinity.engine.migration_helpers import promote_plaintext_to_html

logger = logging.getLogger("fullfinity")


async def promote_terms_conditions_to_html(env):
    """Rewrite plain-text Terms & Conditions as HTML, keeping the line structure the author
    typed.

    The field's editor is now a rich-text one, so the stored value has to be the markup that
    editor round-trips — left alone, the first save would drop the author's newlines
    permanently. (Rental ships no agreement template yet, unlike sales/purchase/invoicing;
    when it does, it will render this the same way they do — unescaped.)

    Only rows that are still plain text are touched, so a replay changes nothing.
    """
    if env.model_registry.get("RentalOrder") is None:
        return
    rewritten = await promote_plaintext_to_html(env, "RentalOrder", "terms_conditions")
    if rewritten:
        logger.info(
            "Rewrote the terms & conditions on %d rental order(s) as HTML, so the clause "
            "breaks the author typed survive when the agreement is rendered",
            rewritten,
        )


async def seed_product_rental_quantity(env):
    """Copy each single-variant product's Units for Rent from its variant onto the product.

    The count lives on the variant (an order line books a variant), and a product without
    variants now shows it on its own form, synced with its sole variant from then on. Rows
    that predate that column hold its default, 0 — so the product form would read 0 units for
    a fleet of eight, and the first save of it would push that 0 onto the variant. Products
    with variants keep 0 here: each variant counts its own.

    One set-based statement, idempotent: a replay copies the same values again.
    """
    if env.model_registry.get("Product") is None:
        return
    product = env.model_registry["Product"]["_table_name"]
    variant = env.model_registry["ProductVariant"]["_table_name"]
    result = await env.conn.execute(
        f'''
        UPDATE "{product}" p
           SET rental_quantity = v.rental_quantity
          FROM "{variant}" v
         WHERE v.product_id = p.id
           AND NOT COALESCE(p.has_variants, FALSE)
           AND (SELECT COUNT(*) FROM "{variant}" w WHERE w.product_id = p.id) = 1
           AND p.rental_quantity IS DISTINCT FROM v.rental_quantity
        '''
    )
    logger.info("Copied Units for Rent onto %s single-variant product(s)", result.split()[-1])


async def record_handover_movements(env):
    """Give every rental already picked up the handover ledger its quantities are now read
    from.

    What a line picked up, returned and lost used to be two numbers on the line; they are now
    sums over its movements (`RentalMovement`). A line that went out before the ledger existed
    has none, so it would read as never picked up. Each gets a Pickup for what went out (all of
    it — a line could not go out in part), a Return for what came back and a Loss for what did
    not, dated with the order's own stamps.

    The returned holds are cut to the moment the goods came back, which is what a hold's end
    now means (utilization reads it): until now a returned hold kept its booked end and the
    order carried the real one.

    Lines that already have movements are skipped, so a replay adds nothing.
    """
    if env.model_registry.get("RentalMovement") is None:
        return
    line_t = env.model_registry["RentalOrderLine"]["_table_name"]
    order_t = env.model_registry["RentalOrder"]["_table_name"]
    move_t = env.model_registry["RentalMovement"]["_table_name"]
    hold_t = env.model_registry["RentalReservation"]["_table_name"]
    rows = await env.conn.fetch(
        f'''
        SELECT l.id, l.quantity, COALESCE(l.qty_returned, 0) AS returned,
               COALESCE(l.qty_lost, 0) AS lost, l.return_condition,
               COALESCE(o.picked_up_at, o.rental_start) AS picked_at,
               o.returned_at, o.rental_start
          FROM "{line_t}" l
          JOIN "{order_t}" o ON o.id = l.order_id
         WHERE o.state IN ('Picked Up', 'Returned', 'Done')
           AND l.display_type = 'Product'
           AND l.product_variant_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM "{move_t}" m WHERE m.rental_line_id = l.id)
        '''
    )
    from fullfinity.engine.base import elevate, get_model
    from fullfinity.engine.utils import utc_now

    Movement = get_model("RentalMovement")
    now = utc_now()
    with elevate():
        for row in rows:
            picked_at = row["picked_at"] or now
            back_at = max(row["returned_at"] or now, picked_at)
            vals = []
            if row["quantity"] > 0:
                vals.append({"kind": "Pickup", "quantity": row["quantity"], "moved_at": picked_at})
            came_back = row["returned"] - row["lost"]
            if came_back > 1e-9:
                vals.append({"kind": "Return", "quantity": came_back, "moved_at": back_at,
                             "condition": row["return_condition"] or "Good"})
            if row["lost"] > 1e-9:
                vals.append({"kind": "Loss", "quantity": row["lost"], "moved_at": back_at,
                             "condition": "Lost"})
            for val in vals:
                await Movement.create(rental_line=row["id"], **val)
    if rows:
        logger.info("Recorded the handovers of %d rental line(s) that went out before the "
                    "handover ledger", len(rows))

    result = await env.conn.execute(
        f'''
        UPDATE "{hold_t}" h
           SET date_to = GREATEST(o.returned_at, h.date_from)
          FROM "{order_t}" o
         WHERE h.rental_order_id = o.id
           AND h.state = 'Returned'
           AND o.returned_at IS NOT NULL
           AND h.date_to IS DISTINCT FROM GREATEST(o.returned_at, h.date_from)
        '''
    )
    logger.info("Ended %s returned rental hold(s) at their return", result.split()[-1])
