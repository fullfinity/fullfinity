from fullfinity.engine.base import *


class MessagingIntegration(Model):
    """Declares the provider-agnostic messaging interface on `Integration`.

    Providers (e.g. `messaging_twilio`) override these, guarding with their own `_is_X`
    and delegating to `super()` for other providers — exactly the pattern the payment
    integrations use for `create_payment_session` / `process_webhook`. Base returns the
    not-supported defaults so the rails are safe even with no provider installed.
    """

    __inherit__ = "Integration"

    async def available_messaging_channels(cls):
        """Channels the active company can send on — the union over its enabled messaging
        integrations. Drives the composer's channel options; [] means Email-only."""
        env = env_ctx.get()
        company_id = env.active_company_ids[0] if env.active_company_ids else None
        q = Q(enabled=True) & Q(integration_category="Messaging")
        if company_id:
            q = q & (Q(company=company_id) | Q(company__isnull=True))
        out = []
        for integ in await cls.filter(q).prefetch_related("module").all():
            for ch in await integ.messaging_channels():
                if ch not in out:
                    out.append(ch)
        return out

    async def messaging_integration_for(cls, channel, company_id=None):
        """The enabled messaging integration that can send `channel` for the company."""
        q = Q(enabled=True) & Q(integration_category="Messaging")
        if company_id:
            q = q & (Q(company=company_id) | Q(company__isnull=True))
        for integ in await cls.filter(q).prefetch_related("module").all():
            if channel in await integ.messaging_channels():
                return integ
        return None

    async def supports_messaging(self) -> bool:
        """Whether this integration can send SMS/WhatsApp."""
        return False

    async def messaging_channels(self) -> list:
        """Channels this integration supports, e.g. ['SMS', 'WhatsApp']."""
        return []

    async def send_message(
        self,
        to,
        body,
        channel="SMS",
        media_url=None,
        from_number=None,
        template_name=None,
        template_variables=None,
    ) -> dict:
        """Send one message. Returns
        {"provider_message_id": str, "status": "Sent"|"Failed", "error_message": str|None}.
        """
        raise NotImplementedError(f"{self.name}: this integration does not implement messaging.")

    async def verify_message_webhook_signature(self, body: bytes, signature: str, headers: dict = None) -> bool:
        """Verify an inbound messaging webhook's signature. Base raises NotImplementedError
        so the route can decide whether to proceed (mirrors the payment webhook)."""
        raise NotImplementedError

    async def sync_whatsapp_templates(self) -> int:
        """Pull WhatsApp templates (and their approval status) from the provider into the
        local WhatsAppTemplate registry. Returns the number synced. Override in providers
        that support WhatsApp templates; base raises NotImplementedError."""
        raise NotImplementedError(f"{self.name}: WhatsApp template sync is not supported.")

    async def action_sync_whatsapp_templates(self):
        """Form action: sync WhatsApp templates from the provider, then toast the count."""
        count = await self.sync_whatsapp_templates()
        return {
            "type": "notification",
            "title": "WhatsApp Templates",
            "message": f"Synced {count} template(s).",
            "notification_type": "success",
        }

    async def process_message_webhook(self, payload: dict, headers: dict = None) -> dict:
        """Normalize a provider webhook to:
          - delivery status: {"kind": "status", "provider_message_id", "status", "error_message"}
          - inbound message: {"kind": "inbound", "from_number", "body", "channel", "media_url",
                              "provider_message_id"}
        """
        raise NotImplementedError
