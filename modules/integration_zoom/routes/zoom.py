# SPDX-License-Identifier: Apache-2.0
"""Zoom's two ways in: the OAuth callback a person returns to after connecting, and the
signed deauthorization notice Zoom sends when someone removes the app on Zoom's side."""

import hashlib
import hmac
import json
import logging
import time

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse

from fullfinity.engine.base import *

from ..models._zoom import IDENTIFIER, complete_zoom_connect

logger = logging.getLogger(__name__)

# A signed notice older (or newer) than this is refused, so a captured one cannot be replayed.
_MAX_SKEW_S = 300


def zoom_signature(secret: str, timestamp: str, body: bytes) -> str:
    """Zoom's webhook signature: "v0=" + hex HMAC-SHA256 of "v0:{timestamp}:{raw body}",
    keyed with the app's Secret Token."""
    message = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_is_valid(secret, headers, body, now=None) -> bool:
    if not secret:
        return False
    timestamp = headers.get("x-zm-request-timestamp") or ""
    signature = headers.get("x-zm-signature") or ""
    try:
        age = abs((now or time.time()) - int(timestamp))
    except ValueError:
        return False
    if age > _MAX_SKEW_S:
        return False
    return hmac.compare_digest(signature, zoom_signature(secret, timestamp, body))


class ZoomController(Controller):
    _name = "zoom"

    @route("/zoom_auth", methods=["GET"], auth="internal")
    async def zoom_auth(self, request: Request):
        """OAuth redirect handler: redeem the state (it must have been started by this same
        signed-in user), exchange the code and store the tokens on that user, then return to
        where the connection was started."""
        code = request.query_params.get("code")
        if not code:
            raise UserError(t("Zoom sign-in was cancelled or refused. Start the connection again."))
        return_url = await complete_zoom_connect(code, request.query_params.get("state"))
        return RedirectResponse(url=return_url)

    @route("/zoom/deauthorize", methods=["POST"], auth="none")
    async def zoom_deauthorize(self, request: Request):
        """Zoom's event notifications for the app. Public — Zoom calls it — and refused
        unless signed with the app's Secret Token (see `handle_zoom_notice`)."""
        status, content = await handle_zoom_notice(request.headers, await request.body())
        return JSONResponse(content, status_code=status)


async def handle_zoom_notice(headers, body, now=None):
    """Verify and apply one Zoom notice; returns (HTTP status, JSON body).

    Fail closed: what an accepted notice does is disconnect someone, so a request without a
    valid, fresh signature is refused before anything is read from it.

    - `endpoint.url_validation`: Zoom checking the address; answered with the HMAC of its
      plain token.
    - `app_deauthorized`: someone removed the app in Zoom. Their tokens are forgotten, as Zoom
      requires of an app its user deauthorizes.
    """
    with elevate():
        integration = await get_model("Integration").filter(identifier=IDENTIFIER).first()
    secret = integration.zoom_webhook_secret if integration else None
    if not signature_is_valid(secret, headers, body, now=now):
        logger.warning("Zoom notice refused: missing, stale or invalid signature")
        return 401, {"error": "Invalid signature"}
    try:
        event = json.loads(body)
    except ValueError:
        return 400, {"error": "Invalid payload"}
    name = event.get("event")
    payload = event.get("payload") or {}

    if name == "endpoint.url_validation":
        plain = str(payload.get("plainToken") or "")
        encrypted = hmac.new(secret.encode(), plain.encode(), hashlib.sha256).hexdigest()
        return 200, {"plainToken": plain, "encryptedToken": encrypted}

    if name == "app_deauthorized":
        zoom_user_id = payload.get("user_id")
        if zoom_user_id:
            with elevate():
                users = await get_model("User").filter(zoom_user_id=str(zoom_user_id)).all()
                for user in users:
                    await user.update(zoom_access_token=None, zoom_refresh_token=None,
                                      zoom_token_expiry=None, zoom_user_id=None)
            logger.info("Zoom deauthorized by its user: %d connection(s) forgotten", len(users))
        return 200, {"status": "ok"}

    return 200, {"status": "ignored"}
