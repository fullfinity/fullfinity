# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CampaignMessage(Model):
    """Re-check a campaign send's consent at the moment it leaves the queue.

    A campaign resolves its audience minus the suppression list when it ENQUEUES, but the
    rows then wait — staggered by `stagger_per_hour`, or scheduled by an automation step —
    and a recipient can unsubscribe in between. `send_now` asks `_withhold_reason` right
    before delivery; for a message a campaign queued (a `CampaignRecipient` links it), the
    campaign answers with the same consent rules it applied at enqueue. The recipient is
    then reported as Suppressed by the stats rollup, never as Failed.

    Every channel's campaign sends are decided here (the phone bridge supplies the phone
    suppression lookup through `Campaign._address_suppressed`). An email that no campaign sent (an
    invoice, a password reset, an appointment confirmation) is not withheld for being on the
    suppression list: an unsubscribe is an opt-out from marketing, and the law it answers
    (CAN-SPAM, PECR/GDPR) exempts transactional mail — while the list also holds hard
    bounces, which must not silently swallow a customer's invoice once their mailbox works
    again. Phone channels differ — see the campaign_messaging bridge.
    """

    __inherit__ = "Message"

    async def _withhold_reason(self):
        reason = await super()._withhold_reason()
        if reason:
            return reason
        # The queue is flushed as no one in particular, and a send started from the UI runs as
        # its user — neither is entitled to read the campaign ledger or the opt-out list, and
        # neither may be the reason an opt-out is ignored.
        with elevate():
            recipient = await (
                get_model("CampaignRecipient").filter(message=self.id).prefetch_related("campaign").first()
            )
            if not recipient or not recipient.campaign:
                return None
            return await recipient.campaign._consent_withdrawn(recipient)
