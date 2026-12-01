# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What merging tickets means for SLA clocks."""

from fullfinity.engine.base import *


class HelpdeskTicketMergeSla(Model):
    __inherit__ = "HelpdeskTicket"

    async def _merge_transfer(self, others):
        """The surviving ticket keeps its own targets; the merged tickets' running clocks stop.

        A duplicate is the same request asked twice, and the customer is owed one answer, which
        the surviving ticket's clocks already measure. Left running, a merged ticket's clock
        would be marked Breached by the overnight check for a ticket nobody can work on any
        more, and count against the team in every SLA report. So its **running** clocks are
        removed. Settled ones (met or breached before the merge) stay on it: they record what
        actually happened, and rewriting them would change history the reports already showed.
        Nor are they moved: two First Response clocks on one ticket would measure the same
        reply twice."""
        await super()._merge_transfer(others)
        await get_model("HelpdeskSLAStatus").filter(
            Q(ticket__in=[other.id for other in others]) & Q(status="Ongoing")
        ).delete()
