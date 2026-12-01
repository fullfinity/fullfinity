# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class MessagingIntegration(Model):
    """Declares the provider-agnostic messaging interface on `Integration`.

    Providers (e.g. `messaging_twilio`) override these, guarding with their own `_is_X`
    and delegating to `super()` for other providers — exactly the pattern the payment
    integrations use for `create_payment_session` / `process_webhook`. Base returns the
    not-supported defaults so the rails are safe even with no provider installed.
    """

    __inherit__ = "Integration"

    @Model.client_callable
    async def available_messaging_channels(cls):
        """Channels the active company can send on — the union over its enabled messaging
        integrations. Drives the composer's channel options; [] means Email-only."""
        # `Integration` is a shared record; `enabled` is company_scoped, so the enabled
        # providers already resolve against the company in force — no company FK.
        out = []
        for integ in await get_model("Integration").providers("messaging"):
            for ch in await integ.messaging_channels():
                if ch not in out:
                    out.append(ch)
        return out

    async def messaging_integration_for(cls, channel, company_id=None):
        """The enabled messaging integration that can send `channel` for the company."""
        # `enabled` is company_scoped — act as the requested company so it resolves for
        # that company. `as_company` nests and restores, and a falsy id is a no-op.
        with as_company(company_id):
            for integ in await get_model("Integration").providers("messaging"):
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
        {"provider_message_id": str, "status": "Sent"|"Failed"|"Opted Out", "error_message": str|None}.

        "Opted Out" means the provider refused because the recipient opted out on its side
        (e.g. replied STOP to the carrier) — permanent until they opt back in — so the
        message is withheld rather than retried, and the number is recorded as opted out.
        A temporary refusal (a rate or engagement limit) is "Failed", which is retried.
        """
        raise NotImplementedError(f"{self.name}: this integration does not implement messaging.")

    async def verify_message_webhook_signature(self, body: bytes, signature: str, headers: dict = None) -> bool:
        """Verify an inbound messaging webhook's signature. Raise NotImplementedError when
        verification cannot be performed (no implementation, or a provider setting it needs
        is missing) — the webhook route then REFUSES the callback with 401. There is no
        unverified path: an accepted callback files messages as a contact."""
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
            "type": "notify",
            "title": "WhatsApp Templates",
            "message": t_plural("Synced {count} template.", "Synced {count} templates.", count=count),
            "color": "green",
        }

    async def process_message_webhook(self, payload: dict, headers: dict = None) -> dict:
        """Normalize a provider webhook to:
          - delivery status: {"kind": "status", "provider_message_id", "status", "error_message"}
          - inbound message: {"kind": "inbound", "from_number", "body", "channel", "media_url",
                              "provider_message_id"}
        """
        raise NotImplementedError
