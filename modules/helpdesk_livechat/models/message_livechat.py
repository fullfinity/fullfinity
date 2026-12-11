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

    async def create_message(
        cls,
        body: str,
        subject: str,
        author,
        message_type: str,
        model: str,
        document: int,
        contacts: list,
        attachments: list,
        send=False,
        send_immediately=False,
        layout="Personal",
        notify=(),
    ):
        """How an agent's reply reaches a live-chat visitor is decided HERE, when it is saved —
        not by the screen it was typed on, which can only guess from a presence check a few
        seconds old (a visitor leaving inside that gap got neither the live message nor an
        email).

        While the chat is open the reply is never emailed by itself:
        - the visitor is at the widget → it reaches them live (the create pushes it);
        - they have left → the chat ends shortly and its transcript, which includes the reply,
          is the one email they get (an email now and the transcript later sent it twice).

        A reply naming recipients explicitly is the sender's own choice and is left alone, as
        is everything once the chat has ended — the ticket's ordinary email path takes over."""
        session = None
        if model == "HelpdeskTicket" and document and message_type == "Message" and not contacts:
            session = await get_model("LiveChatSession").filter(
                ticket=int(document), status="Active"
            ).order_by("id DESC").first()
        if session is None:
            return await super().create_message(
                body, subject, author, message_type, model, document, contacts, attachments,
                send=send, send_immediately=send_immediately, layout=layout, notify=notify,
            )
        message = await super().create_message(
            body, subject, author, message_type, model, document, contacts, attachments,
            send=False, send_immediately=send_immediately, layout=layout, notify=notify,
        )
        visitor = await session.visitor_contact()
        is_visitor = author is not None and visitor is not None and author.id == visitor.id
        if not is_visitor and not await session.is_online():
            await session.deliver_reply_to_absent_visitor(message)
        return message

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
