# SPDX-License-Identifier: Apache-2.0
"""A chat ends when its ticket is solved, not only when it goes quiet.

The idle sweep is the trigger that fires for most conversations, but an agent who solves the
ticket while the visitor is still connected has ended the conversation just as definitely —
and waiting out the silence window before telling the visitor would send their transcript long
after the exchange stopped mattering. Both paths call `LiveChatSession.close()`, which is
idempotent about the email, so a ticket solved seconds before the sweep still sends once.
"""

from fullfinity.engine.base import *


class HelpdeskTicketLivechat(Model):
    __inherit__ = "HelpdeskTicket"

    async def update(cls, records, **vals):
        # Detect the transition before super() consumes vals (base HelpdeskTicket.update
        # derives `closed_at` from it), the same way the SLA and CSAT extensions do.
        is_close = None
        if "stage" in vals:
            new_stage = vals["stage"]
            if new_stage is not None and not isinstance(new_stage, Model):
                new_stage = await get_model("HelpdeskStage").filter(id=new_stage).first()
            if new_stage is not None:
                is_close = bool(new_stage.is_close)

        result = await super().update(records, **vals)

        if is_close:
            for ticket in records:
                sessions = await get_model("LiveChatSession").filter(
                    ticket=ticket.id, status="Active"
                ).all()
                for session in sessions:
                    await session.close()
        return result
