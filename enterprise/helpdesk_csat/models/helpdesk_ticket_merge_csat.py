# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What merging tickets means for satisfaction ratings."""

from fullfinity.engine.base import *


class HelpdeskTicketMergeCsat(Model):
    __inherit__ = "HelpdeskTicket"

    async def _merge_transfer(self, others):
        """Ratings move with the conversation they rate. The merge is refused across
        customers, so a rating always stays with the customer who gave it; the surviving
        ticket's Satisfaction then reads the latest rating across all of them."""
        await super()._merge_transfer(others)
        await get_model("HelpdeskRating").filter(
            ticket__in=[other.id for other in others]
        ).update(ticket=self.id)
