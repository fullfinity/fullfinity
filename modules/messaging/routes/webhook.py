"""
Messaging Webhook Controller

Receives provider callbacks for the messaging integrations: delivery-status updates
for outbound messages (sent → delivered → read → failed) and inbound replies from
customers. Mirrors the payment webhook — public endpoint, signature verified per
integration, dispatched to the integration's own implementation.
"""

import json
import logging
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import get_model
from fullfinity.engine.controller import Controller, route


logger = logging.getLogger(__name__)


class MessagingWebhookController(Controller):
    _name = "messaging_webhook"

    @route("/messaging/webhook/{integration_id}", methods=["POST"], auth="none")
    async def handle_webhook(self, request: Request, integration_id: int):
        """Universal messaging webhook. Public (auth='none') — called by the provider;
        security is the per-integration signature verification."""
        Integration = get_model("Integration")
        integration = await Integration.filter(id=integration_id).first()
        if not integration:
            logger.warning("Messaging webhook for unknown integration: %s", integration_id)
            return JSONResponse({"error": "Integration not found"}, status_code=404)

        body = await request.body()
        signature = (
            request.headers.get("X-Twilio-Signature")
            or request.headers.get("X-Signature")
            or request.headers.get("X-Hub-Signature-256")
            or request.headers.get("Signature")
            or ""
        )

        try:
            valid = await integration.verify_message_webhook_signature(
                body, signature, headers=dict(request.headers)
            )
            if not valid:
                logger.warning("Invalid messaging webhook signature for integration %s", integration_id)
                return JSONResponse({"error": "Invalid signature"}, status_code=401)
        except NotImplementedError:
            logger.warning("Messaging integration %s has no webhook verification", integration_id)

        # Parse payload — JSON, or form-encoded (Twilio posts application/x-www-form-urlencoded).
        try:
            payload = json.loads(body)
        except Exception:
            payload = {k: (v[0] if len(v) == 1 else v) for k, v in parse_qs(body.decode()).items()}

        try:
            result = await integration.process_message_webhook(payload, headers=dict(request.headers)) or {}
        except NotImplementedError:
            return JSONResponse({"status": "ignored"})
        except Exception as e:
            logger.error("Messaging webhook processing error: %s", e, exc_info=True)
            # 200 so the provider doesn't retry a permanent failure
            return JSONResponse({"status": "error", "message": str(e)})

        Message = get_model("Message")
        kind = result.get("kind")
        if kind == "status" and result.get("provider_message_id"):
            msg = await Message.filter(provider_message_id=result["provider_message_id"]).first()
            if msg:
                await msg.apply_status(result.get("status"), error_message=result.get("error_message"))
        elif kind == "inbound":
            await Message.record_inbound(
                integration,
                from_number=result.get("from_number"),
                body=result.get("body"),
                channel=result.get("channel", "SMS"),
                provider_message_id=result.get("provider_message_id"),
                media_url=result.get("media_url"),
            )

        return JSONResponse({"status": "ok"})
