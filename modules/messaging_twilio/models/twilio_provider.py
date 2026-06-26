from fullfinity.engine.base import *

import base64
import hashlib
import hmac
import json
import logging
from urllib.parse import parse_qs

import httpx

logger = logging.getLogger(__name__)

TWILIO_API = "https://api.twilio.com/2010-04-01"
TWILIO_CONTENT_API = "https://content.twilio.com"


class TwilioIntegration(Model):
    """Twilio SMS + WhatsApp provider (BYOK). Extends Integration with the messaging
    hooks, guarding with `_is_twilio` and delegating to `super()` for other providers —
    exactly like the payment providers. Sends via the Twilio Messages API; delivery
    status and inbound replies arrive on /messaging/webhook/{id}."""

    __inherit__ = "Integration"

    twilio_account_sid = Char(max_length=64, description="Account SID", hint="From the Twilio Console", company_scoped=True)
    twilio_auth_token = Char(max_length=128, description="Auth Token", hint="From the Twilio Console", company_scoped=True)
    twilio_from_number = Char(max_length=32, description="SMS From Number", hint="Your Twilio number, E.164 (e.g. +14155551234)", company_scoped=True)
    twilio_messaging_service_sid = Char(max_length=64, description="Messaging Service SID", hint="Optional — use a Messaging Service instead of a single number", company_scoped=True)
    twilio_whatsapp_from = Char(max_length=32, description="WhatsApp From Number", hint="Your WhatsApp sender, E.164 (without the 'whatsapp:' prefix)", company_scoped=True)
    twilio_webhook_base = Char(max_length=255, description="Webhook Base URL", hint="Public base URL for delivery/inbound callbacks, e.g. https://erp.example.com", company_scoped=True)

    async def _is_twilio(self) -> bool:
        await self.fetch_related("module")
        return self.module and self.module.identifier == "messaging_twilio"

    async def enable_integration(self):
        if await self._is_twilio():
            if not self.twilio_account_sid:
                raise UserError("Please enter your Twilio Account SID before enabling.")
            if not self.twilio_auth_token:
                raise UserError("Please enter your Twilio Auth Token before enabling.")
        await super().enable_integration()

    async def supports_messaging(self) -> bool:
        if not await self._is_twilio():
            return await super().supports_messaging()
        return True

    async def messaging_channels(self) -> list:
        if not await self._is_twilio():
            return await super().messaging_channels()
        channels = ["SMS"]
        if self.twilio_whatsapp_from:
            channels.append("WhatsApp")
        return channels

    def _status_callback(self):
        if not self.twilio_webhook_base:
            return None
        return f"{self.twilio_webhook_base.rstrip('/')}/messaging/webhook/{self.id}"

    async def send_message(
        self, to, body, channel="SMS", media_url=None, from_number=None,
        template_name=None, template_variables=None,
    ) -> dict:
        if not await self._is_twilio():
            return await super().send_message(
                to, body, channel, media_url, from_number, template_name, template_variables
            )
        if not (self.twilio_account_sid and self.twilio_auth_token):
            return {"status": "Failed", "error_message": "Twilio credentials are not configured."}

        to_addr = (to or "").strip()
        data = {"Body": body or ""}
        if channel == "WhatsApp":
            sender = from_number or self.twilio_whatsapp_from
            if not sender:
                return {"status": "Failed", "error_message": "No WhatsApp sender configured."}
            data["From"] = sender if sender.startswith("whatsapp:") else f"whatsapp:{sender}"
            data["To"] = to_addr if to_addr.startswith("whatsapp:") else f"whatsapp:{to_addr}"
        else:
            data["To"] = to_addr
            if self.twilio_messaging_service_sid and not from_number:
                data["MessagingServiceSid"] = self.twilio_messaging_service_sid
            else:
                sender = from_number or self.twilio_from_number
                if not sender:
                    return {"status": "Failed", "error_message": "No SMS sender number configured."}
                data["From"] = sender
        if template_name:
            # WhatsApp template: Twilio renders from the Content template (ContentSid),
            # so there's no free-form Body — pass the positional variables as ContentVariables.
            data.pop("Body", None)
            data["ContentSid"] = template_name
            if template_variables:
                vars_map = (
                    {str(k): str(v) for k, v in template_variables.items()}
                    if isinstance(template_variables, dict)
                    else {str(i): str(v) for i, v in enumerate(template_variables, 1)}
                )
                data["ContentVariables"] = json.dumps(vars_map)
        elif media_url:
            data["MediaUrl"] = media_url
        callback = self._status_callback()
        if callback:
            data["StatusCallback"] = callback

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    f"{TWILIO_API}/Accounts/{self.twilio_account_sid}/Messages.json",
                    data=data,
                    auth=(self.twilio_account_sid, self.twilio_auth_token),
                )
                resp.raise_for_status()
                result = resp.json()
            return {"provider_message_id": result.get("sid"), "status": "Sent", "error_message": None}
        except httpx.HTTPStatusError as e:
            return {"status": "Failed", "error_message": f"Twilio error: {e.response.text}"}
        except Exception as e:
            return {"status": "Failed", "error_message": str(e)}

    async def verify_message_webhook_signature(self, body: bytes, signature: str, headers: dict = None) -> bool:
        if not await self._is_twilio():
            return await super().verify_message_webhook_signature(body, signature, headers)
        # Twilio signs (exact callback URL + each POST param as key+value, sorted by key),
        # HMAC-SHA1 with the auth token, Base64. We need the exact URL, so this requires the
        # configured webhook base; without it we can't verify (route logs and continues).
        if not (self.twilio_auth_token and self.twilio_webhook_base):
            raise NotImplementedError
        if not signature:
            return False
        params = {k: (v[0] if len(v) == 1 else v) for k, v in parse_qs(body.decode()).items()}
        url = f"{self.twilio_webhook_base.rstrip('/')}/messaging/webhook/{self.id}"
        signed = url + "".join(f"{k}{params[k]}" for k in sorted(params))
        computed = base64.b64encode(
            hmac.new(self.twilio_auth_token.encode(), signed.encode("utf-8"), hashlib.sha1).digest()
        ).decode()
        return hmac.compare_digest(computed, signature)

    async def process_message_webhook(self, payload: dict, headers: dict = None) -> dict:
        if not await self._is_twilio():
            return await super().process_message_webhook(payload, headers)
        sid = payload.get("MessageSid") or payload.get("SmsSid")
        status = payload.get("MessageStatus") or payload.get("SmsStatus")
        # A status callback carries a status but no inbound Body.
        if status and not payload.get("Body"):
            err = payload.get("ErrorCode")
            return {
                "kind": "status",
                "provider_message_id": sid,
                "status": status,
                "error_message": f"Twilio error {err}" if err else None,
            }
        # Otherwise it's an inbound message.
        frm = payload.get("From") or ""
        return {
            "kind": "inbound",
            "from_number": frm.replace("whatsapp:", ""),
            "body": payload.get("Body"),
            "channel": "WhatsApp" if frm.startswith("whatsapp:") else "SMS",
            "provider_message_id": sid,
            "media_url": payload.get("MediaUrl0"),
        }

    def _content_body(self, content):
        """Extract the body text + placeholder count from a Twilio Content item."""
        import re

        for tdef in (content.get("types") or {}).values():
            if isinstance(tdef, dict) and tdef.get("body"):
                body = tdef["body"]
                return body, len(set(re.findall(r"\{\{\s*(\d+)\s*\}\}", body)))
        return "", len(content.get("variables") or {})

    async def sync_whatsapp_templates(self) -> int:
        """Pull Twilio Content templates + their WhatsApp approval status into the local
        WhatsAppTemplate registry. Returns the count synced."""
        if not await self._is_twilio():
            return await super().sync_whatsapp_templates()
        if not (self.twilio_account_sid and self.twilio_auth_token):
            raise UserError("Twilio credentials are not configured.")
        WhatsAppTemplate = get_model("WhatsAppTemplate")
        auth = (self.twilio_account_sid, self.twilio_auth_token)
        synced = 0
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{TWILIO_CONTENT_API}/v1/Content?PageSize=100", auth=auth)
            resp.raise_for_status()
            for content in resp.json().get("contents", []):
                sid = content.get("sid")
                if not sid:
                    continue
                body, var_count = self._content_body(content)
                status = "Pending"
                try:
                    ar = await client.get(f"{TWILIO_CONTENT_API}/v1/Content/{sid}/ApprovalRequests", auth=auth)
                    if ar.status_code == 200:
                        wa = (ar.json().get("whatsapp") or {})
                        status = {"approved": "Approved", "rejected": "Rejected"}.get(
                            (wa.get("status") or "").lower(), "Pending"
                        )
                except httpx.HTTPError:
                    pass
                vals = {
                    "display_name": content.get("friendly_name") or sid,
                    "name": content.get("friendly_name") or sid,
                    "language": content.get("language") or "en_US",
                    "body": body,
                    "variable_count": var_count,
                    "status": status,
                    "integration": self.id,
                    "provider_content_sid": sid,
                    "company": self.company_id,
                }
                existing = await WhatsAppTemplate.filter(provider_content_sid=sid, integration=self.id).first()
                if existing:
                    await existing.update(**vals)
                else:
                    await WhatsAppTemplate.create(**vals)
                synced += 1
        return synced
