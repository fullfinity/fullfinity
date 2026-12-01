# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from fullfinity.engine.jinja_filters import text_environment
from fullfinity.modules.campaign.models._render import block_jinja_env


PHONE_CHANNELS = ("SMS", "WhatsApp")


class CampaignMessaging(Model):
    """Enables the SMS and WhatsApp channels on Campaign by overriding the channel hooks the
    base app exposes. Both phone channels ride the exact same audiences, suppression, ledger,
    and stats machinery as email — only the composer and the delivered message differ:

    - **SMS** — a short text body (merge-field capable) sent through the messaging provider.
    - **WhatsApp** — business-initiated broadcasts must use a **pre-approved template**
      (a hard precondition of the channel), with its variables mapped to merge fields.

    The actual send still goes through the shared `Message.cron_flush` → the messaging
    provider; this bridge only builds the right Message row per recipient.
    """

    __inherit__ = "Campaign"

    # SMS composer — a text medium, so no block builder.
    sms_body = Text(description="SMS Message", hint="Supports merge fields, e.g. {{ contact.name }}")

    # WhatsApp composer — an approved template + a mapping of its {{1}},{{2}}… variables to
    # merge-field expressions evaluated per recipient.
    whatsapp_template = ManyToOne(
        "WhatsAppTemplate", related_name="campaigns", on_delete="SET NULL", description="WhatsApp Template",
    )
    whatsapp_variables = JSON(description="Template Variables")

    # ---- channel hook overrides ----

    def _channel_supported(self) -> bool:
        return self.channel in ("Email",) + PHONE_CHANNELS

    def _recipient_snapshot_field(self) -> str:
        return "number" if self.channel in PHONE_CHANNELS else super()._recipient_snapshot_field()

    async def _resolve_recipient(self, record):
        if self.channel in PHONE_CHANNELS:
            contact, _email = await self._resolve_contact(record)
            phone = ""
            if contact and contact.phone:
                phone = contact.phone.strip()
            elif "phone" in record._fields and record.phone:
                phone = record.phone.strip()
            return contact, (phone or None)
        return await super()._resolve_recipient(record)

    async def _address_suppressed(self, addresses: set) -> set:
        if self.channel in PHONE_CHANNELS:
            return await get_model("SuppressionList").suppressed_phones(list(addresses))
        return await super()._address_suppressed(addresses)

    async def _already_sent_addresses(self) -> set:
        if self.channel in PHONE_CHANNELS:
            recs = await get_model("CampaignRecipient").filter(campaign=self.id).all()
            return {r.number for r in recs if r.number}
        return await super()._already_sent_addresses()

    async def _channel_eligible(self, record, contact, address) -> bool:
        if self.channel == "WhatsApp":
            # A campaign is business-initiated: an approved template makes every opted-in
            # contact reachable; without one, only contacts inside the 24h free-form window.
            if self.whatsapp_template_id:
                return True
            Message = get_model("Message")
            return await Message.whatsapp_window_open(contact.id) if contact else False
        return await super()._channel_eligible(record, contact, address)

    async def _messaging_integration(self):
        integration = await get_model("Integration").messaging_integration_for(
            self.channel, company_id=self.company_id
        )
        if not integration:
            raise UserError(t("No enabled provider is configured for {channel}.", channel=self.channel))
        return integration

    def _render_text(self, text: str, record, contact) -> str:
        """Merge fields, per recipient. NOT caught: falling back to the raw text sent customers
        the literal `{{ contact.name }}` markup and counted it as delivered. A template that
        does not render stops the send with the reason (a scheduled send records it on the
        campaign), and the message is never built."""
        # An SMS is plain text — through the HTML block environment "Tom & Jerry" would
        # arrive as "Tom &amp; Jerry".
        return text_environment(block_jinja_env).from_string(text or "").render(
            record=record, contact=contact, campaign=self
        )

    async def _build_message(self, record, contact, address, variant, index):
        """Build the phone Message for SMS/WhatsApp (email falls through to the base)."""
        if self.channel not in PHONE_CHANNELS:
            return await super()._build_message(record, contact, address, variant, index)

        Message = get_model("Message")
        integration = await self._messaging_integration()
        common = dict(
            delivery_channel=self.channel,
            direction="Outbound",
            message_type="Message",
            integration=integration.id,
            to_number=address,
            tracking_identifier=self._new_tracking_id(),
            company=self.company_id,
            scheduled_at=self._stagger_time(index),
            send_state="Queued",
        )
        if self.channel == "SMS":
            body = self._render_text(self.sms_body, record, contact)
            msg = await Message.create(content=body, name=self.name, **common)
        else:  # WhatsApp — approved template + per-recipient variable values
            await self.fetch_related("whatsapp_template")
            template = self.whatsapp_template
            if not template:
                raise UserError("A WhatsApp campaign needs an approved template.")
            variables = {
                str(k): self._render_text(str(v), record, contact)
                for k, v in (self.whatsapp_variables or {}).items()
            }
            body = template.render(variables)
            msg = await Message.create(
                content=body,
                name=self.name,
                template_name=(template.provider_content_sid or template.name),
                template_variables=variables,
                **common,
            )
        return msg[0] if not isinstance(msg, int) else msg

    # A test send on a phone channel needs a number, not the current user's email.
    async def action_test_send(self, to_email: str = None):
        if self.channel not in PHONE_CHANNELS:
            return await super().action_test_send(to_email)
        env = env_ctx.get()
        number = to_email  # reused param carries the destination
        if not number and env and env.user:
            await env.user.fetch_related("contact")
            if env.user.contact:
                number = env.user.contact.phone
        if not number:
            raise UserError("No test phone number available.")
        await self._build_message(None, None, number.strip(), None, 0)
