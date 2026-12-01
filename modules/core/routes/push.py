# SPDX-License-Identifier: Apache-2.0
"""Web Push (VAPID) subscription + test routes.

The browser subscribes its service worker to the push service, then POSTs the
resulting endpoint/keys here so `send_push` can reach this device later. All
routes are current-user scoped: a subscription always belongs to `env.user`,
and unsubscribe/test only ever touch the caller's own rows.
"""

from typing import Optional
from fastapi import Request
from pydantic import BaseModel

from fullfinity.engine.base import *
from fullfinity.engine.push import send_push


class SubscribeKeys(BaseModel):
    p256dh: str
    auth: str


class SubscribePayload(BaseModel):
    endpoint: str
    keys: SubscribeKeys
    user_agent: Optional[str] = None


class UnsubscribePayload(BaseModel):
    endpoint: str


class PushController(Controller):
    _name = "push"

    @route("/api/push/vapid-public-key", methods=["GET"], auth="internal")
    async def vapid_public_key(self, request: Request):
        """Hand the frontend the applicationServerKey it needs to subscribe.
        Empty string when push isn't configured — the client treats that as
        "push unavailable" and skips the subscribe flow."""
        return {"public_key": get_config("VAPID_PUBLIC_KEY", "") or ""}

    @route("/api/push/subscribe", methods=["POST"], auth="internal")
    async def subscribe(self, request: Request, payload: SubscribePayload):
        """Upsert the caller's subscription for this endpoint.

        The endpoint uniquely identifies a browser/device; re-subscribing
        (keys rotate, or it was previously pruned) refreshes the keys and
        re-activates the row instead of creating a duplicate.
        """
        env = env_ctx.get()
        user = env.user
        if not user:
            raise AccessError("Not authenticated")

        PushSubscription = get_model("PushSubscription")

        # An endpoint identifies one physical device, and it belongs to whoever is
        # subscribing right now. Remove any OTHER user's claim on it — e.g. a previous
        # user who logged out (or whose token expired) without unsubscribing — so their
        # notifications can never be delivered to this device. elevate() because the
        # record rule otherwise scopes the caller to their own rows, hiding the stale
        # ones we need to clean up.
        with elevate():
            stale = await (
                PushSubscription.filter(endpoint=payload.endpoint).exclude(user=user.id).include_archived().all()
            )
            if stale:
                await PushSubscription.delete(list(stale))

        existing = await PushSubscription.filter(user=user.id, endpoint=payload.endpoint).include_archived().first()

        vals = {
            "p256dh": payload.keys.p256dh,
            "auth": payload.keys.auth,
            "user_agent": payload.user_agent,
            "active": True,
        }
        if existing:
            await existing.update(**vals)
        else:
            await PushSubscription.create(user=user.id, endpoint=payload.endpoint, **vals)
        return {"ok": True}

    @route("/api/push/unsubscribe", methods=["POST"], auth="internal")
    async def unsubscribe(self, request: Request, payload: UnsubscribePayload):
        """Deactivate the caller's subscription for this endpoint (browser
        unsubscribed or revoked permission). Scoped to env.user so a client
        can never deactivate another user's device."""
        env = env_ctx.get()
        user = env.user
        if not user:
            raise AccessError("Not authenticated")

        PushSubscription = get_model("PushSubscription")
        subs = await PushSubscription.filter(user=user.id, endpoint=payload.endpoint, active=True).all()
        if subs:
            await PushSubscription.update(list(subs), active=False)
        return {"ok": True}

    @route("/api/push/test", methods=["POST"], auth="internal")
    async def test(self, request: Request):
        """Send a test notification to all of the caller's active subscriptions.
        Returns how many were delivered so the UI can confirm setup worked."""
        env = env_ctx.get()
        user = env.user
        if not user:
            raise AccessError("Not authenticated")

        # Deep-link the test at the caller's own contact record so a single test push
        # verifies the whole chain end-to-end: VAPID delivery -> notification shown ->
        # click -> opens that record's Form. Falls back to /app if there's no contact.
        await user.fetch_related("contact")
        url = "/app"
        data = {}
        if user.contact:
            url = f"/app?open_model=Contact&open_document={user.contact.id}"
            data = {"model": "Contact", "document": user.contact.id}

        delivered = await send_push(
            user.id,
            title="Fullfinity",
            body="Push is working 🎉 — tap to open your contact record",
            url=url,
            data=data,
        )
        return {"delivered": delivered}
