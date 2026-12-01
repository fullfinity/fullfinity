# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CampaignMessagingInbound(Model):
    """An SMS/WhatsApp reply of STOP (or UNSUBSCRIBE, CANCEL, END, QUIT …) puts the sender's
    number on the suppression list; START (or UNSTOP) takes it off again.

    The reply is still filed on the contact's timeline like any other message — the
    keyword only adds the consent change. No confirmation text is sent from here: the
    carrier/provider already answers a STOP (Twilio's Advanced Opt-Out replies on every
    long code), and a second reply to someone who just said stop is exactly the spam the
    rule exists to prevent.
    """

    __inherit__ = "Message"

    async def record_inbound(
        cls, integration, from_number, body, channel="SMS", provider_message_id=None, media_url=None
    ):
        message = await super().record_inbound(
            integration, from_number, body, channel=channel,
            provider_message_id=provider_message_id, media_url=media_url,
        )
        number = (from_number or "").strip()
        keyword = cls.consent_keyword(body)
        if number and keyword:
            SuppressionList = get_model("SuppressionList")
            # The opt-out list is the business's, not the replying contact's to read: the
            # webhook runs as no one in particular.
            with elevate():
                if keyword == "Opt Out":
                    # Stored data, written once and read back as content (like a journal
                    # item's label) — not a catalogue lookup.
                    word = (body or "").strip().rstrip(".!").strip().upper()
                    await SuppressionList.suppress_phone(number, reason=f"Replied {word} ({channel})")
                else:
                    entries = await SuppressionList.filter(phone=number, active=True).all()
                    if entries:
                        await SuppressionList.update(entries, active=False)
        return message


class CampaignMessagingOptOutSend(Model):
    """Withhold EVERY outbound SMS / WhatsApp to a number that has opted out — not only
    campaign sends — checked at the moment of sending.

    Why every message, when an email unsubscribe withholds only campaign mail: a STOP on SMS
    is not a marketing preference, it is the carrier-level opt-out (CTIA, and the US/Canada
    carriers enforce it). Once a number has replied STOP, the carrier refuses *everything*
    from that sender — Twilio's Advanced Opt-Out rejects the send with error 21610, OTPs and
    appointment reminders included — until the number replies START. Sending anyway does
    not reach the person; it only fails, and the queue then retries it as a failure three
    times. WhatsApp has no carrier block, but Meta's Business Policy requires honouring an
    opt-out from all of the business's WhatsApp communication, so the same rule holds there.
    START (handled above) lifts the suppression, and with it this gate.

    The suppression list is phone-keyed for the whole business rather than per sender
    number, so an opt-out reaches every sending number the business uses: the person asked
    the business to stop, not one of its numbers.
    """

    __inherit__ = "Message"

    async def _withhold_reason(self):
        if self.delivery_channel in ("SMS", "WhatsApp") and self.to_number:
            # The queue flushes as no one in particular, and a send from the UI runs as its
            # user — neither needs to read the opt-out list to be bound by it.
            with elevate():
                opted_out = await get_model("SuppressionList").suppressed_phones([self.to_number])
            if opted_out:
                return t(
                    "{number} has opted out and is on the suppression list. A number that "
                    "replied STOP receives messages again once it replies START.",
                    number=self.to_number,
                )
        return await super()._withhold_reason()

    async def _provider_reported_opt_out(self):
        """The provider refused this text because the number opted out with the carrier — a
        STOP that reached the carrier but never our inbound webhook. Record it, so the next
        message to the number is withheld before it is sent rather than refused again."""
        await super()._provider_reported_opt_out()
        if self.to_number:
            with elevate():
                # Stored data, written once and read back as content — not a catalogue lookup.
                await get_model("SuppressionList").suppress_phone(
                    self.to_number, reason=f"Opted out with the carrier ({self.delivery_channel})"
                )
