# SPDX-License-Identifier: Apache-2.0
"""Link a Registration back to the order/line that created it.

On the bridge (not base ``events``) because base ``events`` must not depend on
``sales``. The ``sale_order_line`` link is also the idempotency key: re-firing
the confirm hook reconciles against registrations already created for a line.
"""

from fullfinity.engine.base import *


class RegistrationEvents(Model):
    __inherit__ = "Registration"

    sale_order = ManyToOne(
        "SaleOrder", related_name="event_registrations", on_delete="SET NULL",
        description="Order",
    )
    sale_order_line = ManyToOne(
        "SaleOrderLine", related_name="event_registrations", on_delete="SET NULL",
        description="Order Line",
    )
