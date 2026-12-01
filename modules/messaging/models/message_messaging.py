# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)


class MessagingMessage(Model):
    """Add the SMS / WhatsApp delivery details to the collaborate `Message` table and plug
    the phone channels into the channel-agnostic send lifecycle that core owns.

    The queue/retry/send machinery (send_state, send_now, cron_flush, …) lives on `Message`
    in core — one timeline, one queue, for email + SMS + WhatsApp. This module only adds the
    phone-specific columns and overrides `_deliver_via_provider` to actually call the BYOK
    provider (the same pattern the payment integrations use). Messages thread by
    `model` + `document`, so a sent/received SMS shows in the record's collaboration like email.
    """

    __inherit__ = "Message"

    integration = ManyToOne(
        "Integration", related_name="messages", on_delete="SET NULL", description="Provider"
    )
    to_number = Char(max_length=32, description="To")
    from_number = Char(max_length=32, description="From")
    media_url = Char(max_length=1024, description="Media URL")
    # WhatsApp business-initiated sends need a pre-approved template; held as the provider
    # template handle + its variables.
    template_name = Char(max_length=200, description="Template")
    template_variables = JSON(description="Template Variables")
    provider_message_id = Char(max_length=255, index=True, description="Provider Message ID")
    delivered_at = Datetime(description="Delivered At")

    async def _deliver_via_provider(self):
        """Phone delivery hook (overrides the core NotImplementedError stub). Called by the
        core `send_now` dispatcher for SMS / WhatsApp; returns the provider id to record on
        success, raises on provider failure so core's retry/backoff kicks in."""
        # The provider's credentials are company_scoped, and the queue is flushed by a cron
        # acting for no particular company — so the integration is read as the message's own
        # company. Read outside it, a second company's SMS went out on the first company's
        # provider account (or failed as "not configured").
        with as_company(self.company_id):
            integration = (
                await get_model("Integration").filter(id=self.integration_id).prefetch_related("module").first()
                if self.integration_id else None
            )
            if not integration:
                raise UserError(t("Message has no provider integration."))
            return await self._send_with(integration)

    async def _send_with(self, integration):
        result = (
            await integration.send_message(
                to=self.to_number,
                body=self.content or "",
                channel=self.delivery_channel,
                media_url=self.media_url,
                from_number=self.from_number,
                template_name=self.template_name,
                template_variables=self.template_variables,
            )
            or {}
        )
        if result.get("status") == "Opted Out":
            # The provider/carrier refused because the number opted out there — a STOP our
            # inbound webhook never saw. Retrying cannot succeed, so it is not a failure:
            # record the opt-out (whoever keeps consent overrides the hook) and withhold.
            await self._provider_reported_opt_out()
            return {
                "withheld_reason": result.get("error_message")
                or t("The number has opted out of messages with the carrier."),
            }
        if result.get("status") == "Failed":
            raise UserError(result.get("error_message") or "Provider rejected the message.")
        return {"provider_message_id": result.get("provider_message_id")}

    async def _provider_reported_opt_out(self):
        """The provider said this message's number has opted out (see `send_message`'s
        "Opted Out" status). Messaging keeps no consent list of its own, so it does nothing;
        the campaign_messaging bridge puts the number on the suppression list."""
        return None

    async def apply_status(self, status, error_message=None):
        """Advance state from a provider delivery callback (sent/delivered/read/failed)."""
        new_state = {
            "sent": "Sent",
            "delivered": "Delivered",
            "read": "Read",
            "failed": "Failed",
            "undelivered": "Failed",
        }.get((status or "").lower())
        if not new_state:
            return
        vals = {"send_state": new_state}
        if new_state == "Delivered":
            vals["delivered_at"] = utc_now()
        if error_message:
            vals["error_message"] = error_message
        await self.update(**vals)

    async def queue_message(
        cls,
        integration,
        to_number,
        body,
        channel="SMS",
        contact_id=None,
        author_id=None,
        media_url=None,
        from_number=None,
        template_name=None,
        template_variables=None,
        model=None,
        document=None,
    ):
        """Enqueue an outbound SMS / WhatsApp as a Message threaded onto its record; the
        cron flush (or send_now) sends it. Appears in that record's collaboration immediately."""
        # Fall back to threading on the contact when there's no host record.
        if not model and contact_id:
            model, document = "Contact", contact_id
        return await cls.create(
            # The company whose provider was chosen to send it: the send queue runs for no
            # company, and reads the provider's per-company credentials as this one.
            company=env_ctx.get().company_id,
            delivery_channel=channel,
            direction="Outbound",
            message_type="Message",
            integration=integration.id if integration else None,
            author=author_id,
            to_number=(to_number or "").strip(),
            from_number=from_number,
            content=body,
            media_url=media_url,
            template_name=template_name,
            template_variables=template_variables,
            model=model,
            document=document,
            send_state="Queued",
        )

    async def whatsapp_window_open(cls, contact_id):
        """Whether a free-form WhatsApp message is allowed to this contact right now — i.e.
        they sent us an inbound WhatsApp within the last 24h. Outside that window WhatsApp
        requires a pre-approved template. Inbound messages thread on the contact record."""
        if not contact_id:
            return False
        cutoff = utc_now() - timedelta(hours=24)
        return await cls.filter(
            Q(model="Contact")
            & Q(document=contact_id)
            & Q(direction="Inbound")
            & Q(delivery_channel="WhatsApp")
            & Q(created_date__gte=cutoff)
        ).exists()

    @Model.client_callable
    async def whatsapp_compose_context(cls, contact_id=None):
        """For the composer when WhatsApp is picked: whether the 24h free-form window is
        open for this contact, and the approved templates to offer when it isn't."""
        env = env_ctx.get()
        # The company being acted for — its enabled provider is the one that sends. NOT
        # active_company_ids[0], which is whichever company sorted first in the switcher.
        company_id = env.company_id
        Integration = get_model("Integration")
        integration = await Integration.messaging_integration_for("WhatsApp", company_id=company_id)
        templates = await get_model("WhatsAppTemplate").approved_for(integration.id) if integration else []
        return {"window_open": await cls.whatsapp_window_open(contact_id), "templates": templates}

    @Model.client_callable
    async def compose_send(
        cls, channel, to, body, contact_id=None, document_model=None, document_id=None,
        template_id=None, template_variables=None,
    ):
        """Queue an SMS / WhatsApp from the collaboration composer: resolve the company's enabled
        provider for `channel`, then enqueue it as a Message on the host record (it shows in
        the collaboration alongside email). The phone-channel counterpart to the email composer."""
        env = env_ctx.get()
        # The company being acted for — see whatsapp_compose_context above.
        company_id = env.company_id
        Integration = get_model("Integration")
        integration = await Integration.messaging_integration_for(channel, company_id=company_id)
        if not integration:
            raise UserError(t("No enabled provider is configured for {channel}.", channel=channel))
        number = (to or "").strip()
        if not number and contact_id:
            contact = await get_model("Contact").filter(id=contact_id).first()
            number = (contact.phone or "").strip() if contact else ""
        if not number:
            raise UserError("This recipient has no phone number on file.")

        # WhatsApp template / 24h-window rules. A template is required for a business-initiated
        # message; free-form is only allowed inside the 24h window (an inbound reply).
        template_name = None
        if template_id:
            template = await get_model("WhatsAppTemplate").filter(id=template_id).first()
            if not template:
                raise MissingError("Template not found.")
            if template.status != "Approved":
                raise UserError(t("Template '{display_name}' is not approved yet.", display_name=template.display_name))
            template_name = template.provider_content_sid or template.name
            body = template.render(template_variables)  # store the rendered text for the collaboration
        elif channel == "WhatsApp" and not await cls.whatsapp_window_open(contact_id):
            raise UserError(
                "This contact hasn't messaged in the last 24h, so WhatsApp needs an approved template."
            )

        msg = await cls.queue_message(
            integration,
            number,
            body,
            channel=channel,
            contact_id=contact_id,
            template_name=template_name,
            template_variables=template_variables,
            model=document_model,
            document=document_id,
        )
        return {"ok": True, "id": msg.id, "channel": channel, "state": msg.send_state}

    # The industry-standard SMS consent keywords (CTIA / carrier rules, and what Twilio's own
    # Advanced Opt-Out recognises): a reply that is exactly one of these words opts the
    # sender out of, or back in to, business messages. Matched on the WHOLE reply, trimmed
    # and case-insensitive — "please stop by tomorrow" is a message, not an opt-out.
    OPT_OUT_KEYWORDS = frozenset({"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "OPTOUT", "REVOKE"})
    OPT_IN_KEYWORDS = frozenset({"START", "UNSTOP", "OPTIN"})

    def consent_keyword(cls, body):
        """'Opt Out', 'Opt In', or None for an inbound reply's text — the one answer to
        "is this reply a consent keyword?" (the campaign bridge acts on it)."""
        word = (body or "").strip().rstrip(".!").strip().upper()
        if word in cls.OPT_OUT_KEYWORDS:
            return "Opt Out"
        if word in cls.OPT_IN_KEYWORDS:
            return "Opt In"
        return None

    async def record_inbound(
        cls, integration, from_number, body, channel="SMS", provider_message_id=None, media_url=None
    ):
        """Record an inbound (customer → business) message as a Message threaded onto the
        matching contact, so it surfaces in that contact's collaboration."""
        contact = await get_model("Contact").filter(phone=(from_number or "").strip()).first()
        return await cls.create(
            # The company the provider verified the callback for (the webhook settles it).
            company=env_ctx.get().company_id,
            delivery_channel=channel,
            direction="Inbound",
            message_type="Message",
            integration=integration.id if integration else None,
            author=contact.id if contact else None,
            from_number=from_number,
            content=body,
            media_url=media_url,
            provider_message_id=provider_message_id,
            model="Contact" if contact else None,
            document=contact.id if contact else None,
            send_state="Received",
        )
