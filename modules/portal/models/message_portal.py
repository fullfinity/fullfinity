# SPDX-License-Identifier: Apache-2.0
"""Portal links on outbound mail.

Core delivers every email and knows nothing about the portal, so it asks
`Message._resolve_portal_link()` and emits a "View Online" button when it gets a URL back.
This is the portal's answer: a magic-link token for the record the message is anchored to,
which lets the customer open the live document without an account.

Answering here rather than in each email template is what makes the link universal — it
reaches mail sent ad hoc from a record, a body the customer has since edited, and every document type
a module publishes to the portal, with no per-template work and nothing to keep in step.
"""

from fullfinity.engine.base import *


class MessagePortal(Model):
    __inherit__ = "Message"

    async def _resolve_portal_link(self):
        """The magic-link URL for this message's record, or None when there isn't one.

        None is the ordinary answer, not a failure: a password reset is anchored to no
        record, an internal note goes to a colleague, and plenty of models are never
        published to the portal. Only a message about a portal-published record whose
        customer we can name gets a link.
        """
        if not self.model or not self.document:
            return None  # a password reset is anchored to no record

        return await get_model("PortalAccess").document_url(self.model, self.document)
