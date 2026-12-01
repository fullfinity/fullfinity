# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import timedelta
import logging

logger = logging.getLogger(__name__)


async def post_install():
    """Advance selected demo rentals through the lifecycle so the app shows a
    reserved booking, an out-on-rent order, an overdue one, and a returned one —
    not just a wall of quotes. Only runs on a demo database.

    Each advance is best-effort: a demo-data hiccup (e.g. a missing account when
    later invoiced) must never abort the install. Runs during `rental` install,
    before the rental_inventory bridge composes, so availability is answered from
    the seeded rental_quantity and no physical stock is required."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    RentalOrder = get_model("RentalOrder")

    async def _get(identifier):
        return await RentalOrder.filter(identifier=identifier).first()

    async def _advance(identifier, fn):
        try:
            order = await _get(identifier)
            if order and order.state == "Quote":
                await fn(order)
        except Exception:
            logger.exception("Demo rental advance failed for %s", identifier)

    # Reserved for an upcoming shoot.
    await _advance("demo_rental_order_camera", lambda o: o.action_confirm())

    # The actions stamp the real clock, which on a demo is the moment of install: the goods
    # would read as picked up (and handed back) just now, and Rental → Reports → Utilization
    # would show them out for no time at all. So each handover is dated as its window.
    async def _confirm_pickup(o):
        await o.action_confirm()
        o = await _get(o.identifier)
        await o._complete_pickup(await o._remaining_to_pick_up(), at=o.rental_start)

    # Out on rent right now / out and overdue.
    await _advance("demo_rental_order_pa", _confirm_pickup)
    await _advance("demo_rental_order_scaffold", _confirm_pickup)

    async def _full_cycle(o):
        await _confirm_pickup(o)
        o = await _get(o.identifier)
        await o._complete_return(None, at=o.rental_end)

    # A completed past rental, returned in good condition.
    await _advance("demo_rental_order_drill", _full_cycle)

    async def _site_hire(o):
        await _confirm_pickup(o)
        o = await _get(o.identifier)
        await o.fetch_related("lines")
        line = next(line for line in o.lines or [] if line.display_type == "Product")
        # A tower came back with a bent brace and was swapped for a sound one.
        await o._swap_units(
            line, 1.0, condition="Damaged", damage_charge=60.0,
            note="Bent diagonal brace on one frame.", at=o.rental_start + timedelta(days=50),
        )
        # The months that have run, invoiced as the daily billing run would (left as drafts).
        await (await _get(o.identifier))._bill_periods()

    await _advance("demo_rental_order_site_hire", _site_hire)

    # Accrue late fees on everything currently overdue (as the daily cron would).
    try:
        await RentalOrder.cron_accrue_late_fees()
    except Exception:
        logger.exception("Demo rental late-fee accrual failed")
