# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class AutomationMessaging(Model):
    """An automation's On Reply trigger, for text messages.

    An emailed reply threads under the message it answers, but a text has no such header:
    the provider hands over a number and a body, filed on the contact it came from. So a
    participant has replied to an SMS/WhatsApp send when a text came in from the number it
    was sent to (or from the contact it was sent to) after it went out.

    A consent keyword is not a reply. STOP (or START) is the person withdrawing (or giving)
    consent, not engaging: counting it sent the On Reply branch's follow-up to exactly the
    people who had just asked not to be written to. The keyword answer is
    `Message.consent_keyword` — the same one that puts the number on the suppression list,
    which is what stops the participant's later SMS/WhatsApp steps (`Campaign.enqueue_one`
    checks it on every send)."""

    __inherit__ = "Automation"

    async def _recipient_replied(self, recipient):
        if not recipient.number:
            return await super()._recipient_replied(recipient)
        Message = get_model("Message")
        sender = Q(from_number=recipient.number.strip())
        if recipient.contact_id:
            sender = sender | Q(author=recipient.contact_id)
        texts = await Message.filter(
            Q(direction="Inbound") & sender & Q(created_date__gte=recipient.created_date)
        ).order_by("created_date ASC").all()
        return any(Message.consent_keyword(text.content) is None for text in texts)
