# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class MessageLivechat(Model):
    """Push a new public ticket message to any live visitor over their WebSocket, so the widget
    receives agent replies (and the echo of the visitor's own message) without polling. One seam
    covering every reply path — the agent console (`post_agent_reply`) and the ticket collaboration
    (`create_message`) both land here as a `Message` on the ticket."""

    __inherit__ = "Message"

    async def create(cls, records):
        result = await super().create(records)
        for message in result:
            await message._livechat_push_to_visitor()
        return result

    async def _livechat_push_to_visitor(self):
        # Only public messages on a ticket reach the visitor (never Notes / Tracking).
        if self.model != "HelpdeskTicket" or self.message_type != "Message":
            return
        sessions = await get_model("LiveChatSession").filter(ticket=self.document, status="Active").all()
        if not sessions:
            return
        from fullfinity.engine.websocket import publish_to_token

        for session in sessions:
            # Best-effort: a delivery miss never fails message creation (the visitor also gets
            # the full transcript on its next WS (re)connect).
            try:
                payload = await session.serialize_message(self)
                await publish_to_token(session.token, {"type": "message", "message": payload})
            except Exception:
                pass
