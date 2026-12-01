# SPDX-License-Identifier: Apache-2.0
"""Confirm a held appointment when its order is paid.

Hooks the sales ``_on_order_confirmed`` seam (fired after payment succeeds and the
order auto-confirms) so no confirmation code is patched. Idempotent: only Draft
appointments linked to the order are confirmed, so a re-firing hook never
double-confirms.

Runs elevated: confirming the booking an order paid for is the order's own business, and
whoever confirms the order — a salesperson with no Appointments role, or the shopper on
the storefront — need not be able to read appointments for it to happen.
"""

from fullfinity.engine.base import *


class SaleOrderAppointments(Model):
    __inherit__ = "SaleOrder"

    async def _on_order_confirmed(self):
        await super()._on_order_confirmed()
        with elevate():
            for appt in await get_model("Appointment").filter(sale_order=self.id, state="Draft").all():
                await appt.action_confirm()
