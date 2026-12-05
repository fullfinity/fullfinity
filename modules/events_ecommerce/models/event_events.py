# SPDX-License-Identifier: Apache-2.0
"""What a cancelled event does with the money behind its sold tickets.

An order that bought nothing but tickets to this event, paid online, is refunded in full
through the payment provider — which also reverses the sale in the books (a full refund
cancels the payment and credits the invoice). Anything else is left to a person, because only
a person can split it correctly: an order that also bought other things, or tickets to other
events, or was paid by bank transfer or invoice. That order gets a To Do activity for its
salesperson, so the refund is on someone's list rather than nowhere.
"""

import logging

from fullfinity.engine.base import *
from fullfinity.engine.savepoint import savepoint

logger = logging.getLogger(__name__)


class EventEvents(Model):
    __inherit__ = "Event"

    async def _settle_cancelled_registrations(self, registrations):
        settlement = await super()._settle_cancelled_registrations(registrations)
        by_order = {}
        for reg in registrations:
            if reg.sale_order_id:
                by_order.setdefault(reg.sale_order_id, []).append(reg)
        if not by_order:
            return settlement
        # Elevated: whoever may cancel an event need not be able to read orders or payments,
        # and the refund is the business's own consequence of the cancellation.
        with elevate():
            orders = await get_model("SaleOrder").filter(id__in=list(by_order)).prefetch_related("lines").all()
            for order in orders:
                regs = by_order[order.id]
                if not order.total:
                    continue  # a free ticket bought through the shop: nothing to give back
                outcome = await self._refund_ticket_order(order, regs)
                if outcome == "Pending":
                    await self._schedule_refund_activity(order, len(regs))
                for reg in regs:
                    settlement[reg.id] = outcome
        return settlement

    async def _refund_ticket_order(self, order, regs):
        """Refund `order` through its provider when the whole order is these tickets.
        Returns "Refunded", or "Pending" when a person has to do it."""
        ticket_lines = {reg.sale_order_line_id for reg in regs}
        whole_order = all(
            line.id in ticket_lines or not line.price_total for line in (order.lines or [])
        )
        # Someone on the order already checked in: their ticket was used, so the order is
        # not refunded whole.
        attended = await get_model("Registration").filter(sale_order=order.id, state="Attended").count()
        if not whole_order or attended:
            return "Pending"
        captured = await get_model("PaymentTransaction").filter(
            document_model="SaleOrder", document_id=order.id, state__in=["Captured", "Partially Refunded"],
        ).all()
        if not captured:
            return "Pending"  # paid some other way (or not yet): a person settles it
        try:
            async with savepoint():
                for txn in captured:
                    await txn.action_refund()
        except Exception:  # a gateway failure of any kind leaves it to a person, never half-done
            logger.warning("events: refunding order %s for a cancelled event failed", order.id, exc_info=True)
            return "Pending"
        return "Refunded"

    async def _schedule_refund_activity(self, order, ticket_count):
        """A To Do on the order for whoever owns it: these tickets need refunding."""
        # The order's salesperson, else the event's organizer, else whoever cancelled it —
        # the first of them who is still an active user.
        assignee_user = None
        for candidate in (order.user_id, self.organizer_id, env_ctx.get().user_id):
            if candidate:
                assignee_user = await get_model("User").filter(id=candidate).first()
                if assignee_user is not None:
                    break
        if assignee_user is None:
            logger.warning("events: nobody to give order %s's refund to; the attendees were told.", order.id)
            return
        from fullfinity.engine.jinja_filters import get_language_locale

        # Saved once and read by one person, so written in their language.
        code, _direction = await get_language_locale(env_ctx.get(), language_id=assignee_user.language_id)
        token = language_ctx.set(code)
        try:
            name = t("Refund tickets: {event} was cancelled", event=self.name)
            description = t_plural(
                "{event} was cancelled. {count} ticket on this order needs refunding.",
                "{event} was cancelled. {count} tickets on this order need refunding.",
                count=ticket_count, event=self.name,
            )
        finally:
            language_ctx.reset(token)
        await get_model("Activity").create(
            name=name,
            description=description,
            activity_type=await get_model("ActivityType").resolve_shipped("activity_to_do"),
            model="SaleOrder",
            record=order.id,
            assigned_to=assignee_user,
        )
