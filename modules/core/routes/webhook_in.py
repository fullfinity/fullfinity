# SPDX-License-Identifier: Apache-2.0
"""Inbound webhook receiver.

An "On Webhook" AutomationRule owns a public URL: POST /webhook/in/<db>/<token>. The db is
in the path (external callers send no db header/cookie — see middleware.process_db); the
token identifies the rule and the HMAC signature (signed with the rule's secret) authenticates
the caller. On a valid signature the rule's actions run as the system user with the JSON body
as their payload. Public route (auth="none"): no session, self-authorized by the signature —
the same shape as the payment-gateway webhook receiver.
"""

import json
import logging

from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import elevate_ctx, env_ctx, get_model
from fullfinity.engine.controller import Controller, route

logger = logging.getLogger(__name__)


class InboundWebhookController(Controller):
    _name = "core_inbound_webhook"

    @route("/webhook/in/{db}/{token}", methods=["POST"], auth="none")
    async def handle_inbound(self, request: Request, db: str, token: str):
        from fullfinity.engine.automation_dispatch import run_webhook_rule, verify_webhook_signature

        # No user session — authorize purely by the per-rule signature. Elevate so the
        # ACL-gated rule lookup and the action writes succeed. Scoped to this request.
        elevate_ctx.set(True)
        env = env_ctx.get()  # noqa: F841 — ensures the request env is initialised

        Rule = get_model("AutomationRule")
        rule = await Rule.filter(webhook_token=token, active=True, trigger="On Webhook").first()
        if not rule:
            return JSONResponse({"error": "Unknown webhook"}, status_code=404)

        body = await request.body()
        signature = (
            request.headers.get("X-Fullfinity-Signature")
            or request.headers.get("X-Signature")
            or request.headers.get("X-Webhook-Signature")
            or ""
        )
        if not verify_webhook_signature(rule.webhook_secret, body, signature):
            logger.warning("Invalid inbound webhook signature for rule %s", rule.id)
            return JSONResponse({"error": "Invalid signature"}, status_code=401)

        try:
            payload = json.loads(body) if body else {}
        except Exception:
            return JSONResponse({"error": "Invalid JSON payload"}, status_code=400)

        # run_webhook_rule runs the actions under a savepoint and logs a failure as an "Error"
        # AutomationLog, returning False. A failed run has left nothing behind, so the sender is
        # told with a 5xx and may retry: it used to be told "ok", and then a 200 "error" while
        # the actions were not atomic.
        try:
            ok = await run_webhook_rule(rule, payload)
        except Exception as e:
            logger.error("Inbound webhook processing failed for rule %s: %s", rule.id, e)
            return JSONResponse({"status": "error", "message": str(e)}, status_code=500)
        if not ok:
            return JSONResponse(
                {"status": "error", "message": "The automation failed; see its log."}, status_code=500)
        return JSONResponse({"status": "ok"})
