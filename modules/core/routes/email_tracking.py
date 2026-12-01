# SPDX-License-Identifier: Apache-2.0
from fastapi import Request
from fastapi.responses import Response, RedirectResponse, JSONResponse
from typing import Dict, Any
from fullfinity.engine.base import *
from datetime import datetime
import base64
import urllib.parse

ROUTER_PREFIX = "/api/email"

# 1x1 transparent GIF pixel for tracking
TRACKING_PIXEL_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


class EmailTrackingController(Controller):
    _name = "email_tracking"

    @route("/api/email/track/open/{tracking_id}", methods=["GET"], auth="public")
    async def track_open(self, request: Request, tracking_id: str):
        """
        Track email opens via tracking pixel.
        Returns a 1x1 transparent GIF after recording the open.
        """
        try:
            Message = get_model("Message")
            email = await Message.filter(tracking_identifier=tracking_id).first()

            if email:
                email.open_count = email.open_count + 1
                if not email.opened_at:
                    email.opened_at = utc_now()
                await email.save()
        except Exception as e:
            # Silently fail - tracking shouldn't break email display
            logger.debug(f"Email open tracking failed for {tracking_id}: {e}")

        # Return 1x1 transparent GIF
        return Response(
            content=TRACKING_PIXEL_GIF,
            media_type="image/gif",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
            },
        )

    @route("/api/email/track/click/{tracking_id}", methods=["GET"], auth="public")
    async def track_click(self, request: Request, tracking_id: str):
        """
        Track link clicks and redirect to original URL.
        """
        # Get original URL from query params
        url = request.query_params.get("url", "")

        try:
            Message = get_model("Message")
            email = await Message.filter(tracking_identifier=tracking_id).first()

            if email:
                email.click_count = email.click_count + 1
                if not email.clicked_at:
                    email.clicked_at = utc_now()
                await email.save()
        except Exception as e:
            # Silently fail
            logger.debug(f"Email click tracking failed for {tracking_id}: {e}")

        # Redirect only where the email itself pointed. The address arrives already decoded
        # (query parameters are); decoding it a second time mangled every link containing a '%'.
        # A link whose signature does not match — forged, altered, or sent before links were
        # signed — is not followed silently: anyone could otherwise send a victim to any site
        # through our domain. It gets a page naming where it leads, so an old email still works.
        import hmac

        if not url:
            return RedirectResponse(url="/", status_code=302)
        expected = get_model("Message").click_signature(tracking_id, url)
        if hmac.compare_digest(expected, request.query_params.get("sig", "")):
            return RedirectResponse(url=url, status_code=302)
        return self._leaving_page(url)

    def _leaving_page(self, url: str) -> Response:
        import html

        safe = html.escape(url, quote=True)
        scheme = urllib.parse.urlparse(url).scheme.lower()
        link = (f'<p><a href="{safe}" rel="noopener noreferrer nofollow">{t("Continue")}</a></p>'
                if scheme in ("http", "https") else "")
        body = (
            "<!doctype html><html><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex\">"
            f"<title>{html.escape(t('You are leaving this site'))}</title></head>"
            "<body style=\"font-family:system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 16px\">"
            f"<h1 style=\"font-size:20px\">{html.escape(t('You are leaving this site'))}</h1>"
            f"<p>{html.escape(t('This link leads to:'))}</p>"
            f"<p style=\"word-break:break-all\"><code>{safe}</code></p>"
            f"{link}</body></html>"
        )
        return Response(content=body, media_type="text/html", status_code=200)

    @route("/api/email/webhook/bounce", methods=["POST"], auth="public")
    async def handle_bounce_webhook(self, request: Request):
        """
        Webhook endpoint for email provider bounce notifications.
        Supports common providers: SendGrid, Mailgun, AWS SES.

        Authenticated by the database's token in the address (shown on the Outgoing Mail Server
        form). It used to accept anyone: knowing a message's id was enough to mark it bounced.
        """
        import hmac

        expected = get_model("Message").bounce_webhook_token()
        if not hmac.compare_digest(expected, request.query_params.get("token", "")):
            return JSONResponse(status_code=401, content={"error": "Invalid or missing token"})
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"error": "Invalid JSON body"})

        tracking_id = None
        bounce_reason = None

        # SendGrid format
        if isinstance(body, list):
            # SendGrid sends an array of events
            for event in body:
                if event.get("event") in ["bounce", "dropped", "deferred"]:
                    tracking_id = event.get("smtp-id", "").strip("<>")
                    bounce_reason = event.get("reason", event.get("response", "Unknown bounce"))
                    break
        elif isinstance(body, dict):
            # Mailgun format
            if "Message-Id" in body or body.get("event-data", {}).get("message", {}).get("headers", {}).get(
                "message-id"
            ):
                event_data = body.get("event-data", body)
                tracking_id = event_data.get("message", {}).get("headers", {}).get("message-id", "").strip(
                    "<>"
                ) or body.get("Message-Id", "").strip("<>")
                bounce_reason = event_data.get("delivery-status", {}).get("description") or body.get(
                    "error", "Unknown bounce"
                )

            # AWS SES format (SNS notification)
            elif body.get("notificationType") == "Bounce" or body.get("Type") == "Notification":
                # Parse SNS message if wrapped
                message = body
                if body.get("Type") == "Notification" and body.get("Message"):
                    import json

                    try:
                        message = json.loads(body["Message"])
                    except Exception:
                        message = body

                if message.get("notificationType") == "Bounce":
                    bounce = message.get("bounce", {})
                    mail = message.get("mail", {})
                    tracking_id = mail.get("messageId")
                    bounce_reason = f"{bounce.get('bounceType', 'Unknown')}: {bounce.get('bounceSubType', '')}"

            # Generic/simple format
            elif "tracking_id" in body or "message_id" in body:
                tracking_id = body.get("tracking_id") or body.get("message_id", "").strip("<>")
                bounce_reason = body.get("reason") or body.get("error") or "Unknown bounce"

        if tracking_id:
            try:
                if await get_model("Message").record_delivery_problem(tracking_id, bounce_reason):
                    logger.info(f"Recorded bounce for email {tracking_id}: {bounce_reason}")
            except Exception as e:
                # Not acknowledged: a 200 here meant the provider never retried, the address was
                # never flagged, and mail kept going to it. Recording a bounce is idempotent, so
                # a retry is safe.
                logger.exception(f"Failed to record bounce for {tracking_id}: {e}")
                return JSONResponse(status_code=500, content={"status": "error"})

        return JSONResponse(status_code=200, content={"status": "ok"})

    @route("/api/email/queue/stats", methods=["GET"], auth="internal")
    async def get_queue_stats(self, request: Request):
        """
        Get email queue statistics.
        """
        Message = get_model("Message")

        # Email lives on the Message table now; scope the stats to the email channel.
        email = Q(delivery_channel="Email")
        pending = await Message.filter(email & Q(send_state="Queued")).count()
        sending = await Message.filter(email & Q(send_state="Sending")).count()
        sent = await Message.filter(email & Q(send_state="Sent")).count()
        failed = await Message.filter(email & Q(send_state="Failed")).count()
        bounced = await Message.filter(email & Q(bounced=True)).count()
        opened = await Message.filter(email & Q(opened_at__isnull=False)).count()

        return JSONResponse(
            status_code=200,
            content={
                "pending": pending,
                "sending": sending,
                "sent": sent,
                "failed": failed,
                "bounced": bounced,
                "opened": opened,
            },
        )
