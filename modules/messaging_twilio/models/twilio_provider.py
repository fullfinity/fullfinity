# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

import base64
import hashlib
import hmac
import json
import logging
import re
from urllib.parse import parse_qsl, urlsplit, urlunsplit

# outbound: sends only through Message delivery, which only the live database transmits; template sync only reads.
import httpx

logger = logging.getLogger(__name__)

TWILIO_API = "https://api.twilio.com/2010-04-01"
TWILIO_CONTENT_API = "https://content.twilio.com"
_TIMEOUT_S = 30.0

# Twilio error codes a sender can act on, in the words they need (each a `t()` call so the
# text is extracted and translated at the moment it is shown). Anything else is reported
# by its Twilio error code, which the Twilio console documents.
# https://www.twilio.com/docs/api/errors
_SEND_ERRORS = {
    20003: lambda: t("Twilio refused the Account SID and Auth Token. Check them on the integration."),
    20429: lambda: t("Twilio is limiting how fast messages can be sent. The message will be retried."),
    21211: lambda: t("The recipient's phone number is not a valid number."),
    21408: lambda: t("Your Twilio account is not permitted to send to this country."),
    21606: lambda: t("The sender number cannot send messages. Check the number in your Twilio console."),
    21608: lambda: t("Your Twilio trial account can only send to verified numbers."),
    21610: lambda: t("The recipient has replied STOP and opted out of messages from this number."),
    21612: lambda: t("Twilio cannot route a message from this sender to this recipient."),
    21614: lambda: t("The recipient's number cannot receive text messages."),
    63016: lambda: t("WhatsApp only allows an approved template outside the 24-hour reply window."),
    63007: lambda: t("The WhatsApp sender is not set up on your Twilio account."),
}

# Delivery failures reported on a status callback (ErrorCode).
_DELIVERY_ERRORS = {
    30003: lambda: t("The recipient's phone is unreachable."),
    30004: lambda: t("The message was blocked by the recipient."),
    30005: lambda: t("The recipient's number does not exist."),
    30006: lambda: t("The recipient's number is a landline or cannot receive text messages."),
    30007: lambda: t("The carrier filtered the message as spam."),
    30008: lambda: t("The carrier could not deliver the message."),
    30034: lambda: t("The sender number is not registered for business texting (A2P 10DLC) in the US."),
    63016: lambda: t("WhatsApp only allows an approved template outside the 24-hour reply window."),
}


# 21610 "Attempt to send to unsubscribed recipient": the number replied STOP to this sender
# (number, WhatsApp sender or Messaging Service) and Twilio refuses every message to it until
# it replies START. Reported to the send layer as "Opted Out" — withheld and recorded, never
# retried. WhatsApp's own marketing opt-out (Meta 131050) has no documented Twilio code, and
# 63049 ("Meta chose not to deliver this marketing message") is a delivery LIMIT that may
# clear, not an opt-out — so it stays an ordinary, retried failure.
_OPTED_OUT = 21610


def _twilio_error_code(response):
    try:
        data = response.json()
    except Exception:
        return None
    code = data.get("code") if isinstance(data, dict) else None
    return code if isinstance(code, int) else None


def _twilio_send_error(response) -> str:
    """A user-facing reason for a rejected Messages API call — never Twilio's raw JSON body."""
    try:
        data = response.json()
    except Exception:
        data = {}
    code = data.get("code")
    known = _SEND_ERRORS.get(code) if isinstance(code, int) else None
    if known:
        return known()
    if code:
        return t("Twilio rejected the message (error {code}).", code=code)
    return t("Twilio rejected the message (HTTP {status}).", status=response.status_code)


def _delivery_error(code) -> str | None:
    if not code:
        return None
    try:
        known = _DELIVERY_ERRORS.get(int(code))
    except (TypeError, ValueError):
        known = None
    if known:
        return known()
    return t("Twilio could not deliver the message (error {code}).", code=code)


def twilio_signature(auth_token: str, url: str, body: bytes) -> str:
    """X-Twilio-Signature for a form-encoded POST: the full callback URL, then every POST
    parameter as name+value, names sorted (and each name's values sorted), HMAC-SHA1 with
    the account's Auth Token, Base64.

    Blank values are part of the signature — Twilio posts empty fields (FromCity=, …) on
    inbound messages, and dropping them (`parse_qs`' default) makes every such genuine
    callback fail verification.
    """
    params: dict = {}
    for key, value in parse_qsl(body.decode("utf-8"), keep_blank_values=True):
        params.setdefault(key, []).append(value)
    signed = url
    for key in sorted(params):
        for value in sorted(params[key]):
            signed += key + value
    digest = hmac.new(auth_token.encode("utf-8"), signed.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def _url_variants(url: str) -> list:
    """The callback URL with and without its default port. Twilio signs the URL as it called
    it, and an https URL configured with ':443' (or a proxy that strips it) must still verify
    — the same two forms Twilio's own request validator accepts."""
    parts = urlsplit(url)
    default_port = {"https": 443, "http": 80}.get(parts.scheme)
    host = parts.hostname or ""
    without = urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    with_port = urlunsplit((parts.scheme, f"{host}:{parts.port or default_port}", parts.path, parts.query, parts.fragment))
    return [url] + [u for u in (without, with_port) if u != url]


class TwilioIntegration(Model):
    """Twilio SMS + WhatsApp provider (BYOK). Extends Integration with the messaging
    hooks, guarding with `_is_twilio` and delegating to `super()` for other providers —
    exactly like the payment providers. Sends via the Twilio Messages API; delivery
    status and inbound replies arrive on /messaging/webhook/{id}."""

    __inherit__ = "Integration"

    twilio_account_sid = Char(max_length=64, description="Account SID", hint="From the Twilio Console", company_scoped=True)
    twilio_auth_token = Encrypted(description="Auth Token", hint="From the Twilio Console", company_scoped=True)
    twilio_from_number = Char(max_length=32, description="SMS From Number", hint="Your Twilio number, E.164 (e.g. +14155551234)", company_scoped=True)
    twilio_messaging_service_sid = Char(max_length=64, description="Messaging Service SID", hint="Optional — use a Messaging Service instead of a single number", company_scoped=True)
    twilio_whatsapp_from = Char(max_length=32, description="WhatsApp From Number", hint="Your WhatsApp sender, E.164 (without the 'whatsapp:' prefix)", company_scoped=True)
    twilio_webhook_base = Char(max_length=255, description="Webhook Base URL", hint="Public base URL for delivery/inbound callbacks, e.g. https://erp.example.com. Leave blank to use this server's own address.", company_scoped=True)

    async def _is_twilio(self) -> bool:
        await self.fetch_related("module")
        return self.module and self.module.identifier == "messaging_twilio"

    async def enable_integration(self):
        if await self._is_twilio():
            if not self.twilio_account_sid:
                raise UserError(t("Enter your Twilio Account SID before enabling."))
            if not self.twilio_auth_token:
                raise UserError(t("Enter your Twilio Auth Token before enabling."))
            if not await self._webhook_url():
                raise UserError(
                    t("Set the Webhook Base URL (or the server's public address) so Twilio can report delivery and replies.")
                )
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

    async def _webhook_url(self):
        """The URL Twilio posts delivery status and inbound messages to — and therefore the
        exact URL it signs. The configured Webhook Base URL, else the server's own public
        address, so a connection never ends up unable to verify its own callbacks."""
        base = self.twilio_webhook_base or await get_param("base_url")
        if not base:
            return None
        return f"{base.rstrip('/')}/messaging/webhook/{self.id}"

    async def send_message(
        self, to, body, channel="SMS", media_url=None, from_number=None,
        template_name=None, template_variables=None,
    ) -> dict:
        if not await self._is_twilio():
            return await super().send_message(
                to, body, channel, media_url, from_number, template_name, template_variables
            )
        if not (self.twilio_account_sid and self.twilio_auth_token):
            return {"status": "Failed", "error_message": t("Twilio credentials are not configured.")}

        to_addr = (to or "").strip()
        data = {"Body": body or ""}
        if channel == "WhatsApp":
            sender = from_number or self.twilio_whatsapp_from
            if not sender:
                return {"status": "Failed", "error_message": t("No WhatsApp sender is configured.")}
            data["From"] = sender if sender.startswith("whatsapp:") else f"whatsapp:{sender}"
            data["To"] = to_addr if to_addr.startswith("whatsapp:") else f"whatsapp:{to_addr}"
        else:
            data["To"] = to_addr
            if self.twilio_messaging_service_sid and not from_number:
                data["MessagingServiceSid"] = self.twilio_messaging_service_sid
            else:
                sender = from_number or self.twilio_from_number
                if not sender:
                    return {"status": "Failed", "error_message": t("No SMS sender number is configured.")}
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
        callback = await self._webhook_url()
        if callback:
            data["StatusCallback"] = callback

        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
                resp = await client.post(
                    f"{TWILIO_API}/Accounts/{self.twilio_account_sid}/Messages.json",
                    data=data,
                    auth=(self.twilio_account_sid, self.twilio_auth_token),
                )
        except httpx.TimeoutException:
            return {"status": "Failed", "error_message": t("Twilio did not answer in time. The message will be retried.")}
        except httpx.HTTPError:
            return {"status": "Failed", "error_message": t("Could not reach Twilio. The message will be retried.")}
        if resp.status_code >= 400:
            if _twilio_error_code(resp) == _OPTED_OUT:
                return {"status": "Opted Out", "error_message": _SEND_ERRORS[_OPTED_OUT]()}
            return {"status": "Failed", "error_message": _twilio_send_error(resp)}
        result = resp.json()
        return {"provider_message_id": result.get("sid"), "status": "Sent", "error_message": None}

    async def verify_message_webhook_signature(self, body: bytes, signature: str, headers: dict = None) -> bool:
        """Verify X-Twilio-Signature, and settle which company the callback belongs to.

        The credentials are per company, and a webhook arrives with no company in force, so
        each company's Twilio account is tried — the one whose Account SID the callback names
        first. The company that verifies becomes the request's company (`enter_company`), so
        the inbound message it files and the status it moves belong to that company rather
        than to whichever one the anonymous request happened to resolve.

        Raises NotImplementedError (the route then refuses with 401) when no company has the
        credentials to verify at all; returns False for a missing or wrong signature.
        """
        if not await self._is_twilio():
            return await super().verify_message_webhook_signature(body, signature, headers)
        account_sid = dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True)).get("AccountSid")

        Integration = get_model("Integration")
        with elevate():
            company_ids = [c.id for c in await get_model("Company").filter(active=True).all()]
        candidates = []
        for company_id in company_ids:
            with as_company(company_id):
                with elevate():
                    scoped = await Integration.filter(id=self.id).first()
                url = await scoped._webhook_url()
                if scoped.twilio_auth_token and url:
                    candidates.append((scoped.twilio_account_sid == account_sid, company_id, scoped.twilio_auth_token, url))
        if not candidates:
            raise NotImplementedError
        if not signature:
            return False
        # The account the callback names is tried first; the rest only matter when an account
        # SID is absent or a company's SID was mistyped.
        candidates.sort(key=lambda c: not c[0])
        for _named, company_id, token, url in candidates:
            for variant in _url_variants(url):
                if hmac.compare_digest(twilio_signature(token, variant, body), signature):
                    env_ctx.get().enter_company(company_id)
                    return True
        return False

    async def process_message_webhook(self, payload: dict, headers: dict = None) -> dict:
        if not await self._is_twilio():
            return await super().process_message_webhook(payload, headers)
        sid = payload.get("MessageSid") or payload.get("SmsSid")
        status = payload.get("MessageStatus") or payload.get("SmsStatus")
        # An inbound message carries SmsStatus=received; anything else with a status is a
        # delivery report on a message we sent.
        if status and status.lower() not in ("received", "receiving"):
            return {
                "kind": "status",
                "provider_message_id": sid,
                "status": status,
                "error_message": _delivery_error(payload.get("ErrorCode")),
            }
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
        for tdef in (content.get("types") or {}).values():
            if isinstance(tdef, dict) and tdef.get("body"):
                body = tdef["body"]
                return body, len(set(re.findall(r"\{\{\s*(\d+)\s*\}\}", body)))
        return "", len(content.get("variables") or {})

    async def sync_whatsapp_templates(self) -> int:
        """Pull Twilio Content templates + their WhatsApp approval status into the local
        WhatsAppTemplate registry, following every page. Returns the count synced."""
        if not await self._is_twilio():
            return await super().sync_whatsapp_templates()
        if not (self.twilio_account_sid and self.twilio_auth_token):
            raise UserError(t("Twilio credentials are not configured."))
        WhatsAppTemplate = get_model("WhatsAppTemplate")
        # The company being acted for owns the templates this sync pulls down.
        company_id = env_ctx.get().company_id
        auth = (self.twilio_account_sid, self.twilio_auth_token)
        synced = 0
        url = f"{TWILIO_CONTENT_API}/v1/Content?PageSize=100"
        async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
            while url:
                try:
                    resp = await client.get(url, auth=auth)
                except httpx.HTTPError:
                    raise UserError(t("Could not reach Twilio to fetch WhatsApp templates. Try again shortly."))
                if resp.status_code >= 400:
                    raise UserError(_twilio_send_error(resp))
                page = resp.json()
                for content in page.get("contents", []):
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
                        "company": company_id,
                    }
                    existing = await WhatsAppTemplate.filter(provider_content_sid=sid, integration=self.id).first()
                    if existing:
                        await existing.update(**vals)
                    else:
                        await WhatsAppTemplate.create(**vals)
                    synced += 1
                url = (page.get("meta") or {}).get("next_page_url")
        return synced
