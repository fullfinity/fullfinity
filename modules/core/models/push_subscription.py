# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PushSubscription(Model):
    """A browser Web Push subscription for a user/device.

    Created when a user grants notification permission and the service worker
    registers a push subscription. `send_push` POSTs VAPID-signed messages to
    `endpoint`; a 404/410 from the push service means the subscription is gone,
    so it is pruned. The subscription itself is the user's opt-in to push — there
    is no separate preference flag; the per-document NotificationPreference still
    applies (a "Never" document is never pushed).
    """

    _verbose_name = "Push Subscription"
    _name_field = "endpoint"

    user = ManyToOne(
        "User",
        related_name="push_subscriptions",
        required=True,
        on_delete="CASCADE",
        description="User",
    )
    # The push service endpoint (Google/Mozilla/Apple). Can exceed 255 chars.
    endpoint = Text(required=True, description="Endpoint")
    # Keys from the browser PushSubscription (base64url).
    p256dh = Char(max_length=255, required=True, description="P256DH Key")
    auth = Char(max_length=255, required=True, description="Auth Secret")
    user_agent = Char(max_length=500, description="User Agent")
    active = Boolean(default=True, description="Active")
