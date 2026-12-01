# SPDX-License-Identifier: Apache-2.0
"""What merging tickets means for live chat."""

from fullfinity.engine.base import *


class HelpdeskTicketMergeLivechat(Model):
    __inherit__ = "HelpdeskTicket"

    async def _merge_transfer(self, others):
        """Chat sessions move with their transcript. A session's transcript IS the messages on
        its ticket, and a visitor still connected writes to the session's ticket — left on an
        archived duplicate, the rest of the conversation would land where nobody is looking,
        and an agent's reply on the surviving ticket would never reach the visitor."""
        await super()._merge_transfer(others)
        await get_model("LiveChatSession").filter(
            ticket__in=[other.id for other in others]
        ).update(ticket=self.id)
