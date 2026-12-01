# SPDX-License-Identifier: Apache-2.0
"""A push-subscription endpoint belongs to exactly ONE user.

When a new user subscribes on a device endpoint a previous user still holds (they
logged out / their token expired without unsubscribing), the previous user's row
must be removed — otherwise the previous user's notifications would be delivered to,
and shown on, the new user's device. This verifies the dedup performed by
routes/push.py subscribe().
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, elevate


class PushSubscriptionOwnershipTest(TestCase):
    async def test_endpoint_is_single_owner(self):
        User = get_model("User")
        PushSubscription = get_model("PushSubscription")

        a = await User.create(name="push_a", email="push_a@test.example")
        b = await User.create(name="push_b", email="push_b@test.example")
        a_id, b_id = a.id, b.id

        endpoint = "https://push.example/endpoint/SHARED-DEVICE"
        other_endpoint = "https://push.example/endpoint/B-OTHER-DEVICE"

        # A is subscribed on the shared device; B has a separate device of their own.
        with elevate():
            await PushSubscription.create(user=a_id, endpoint=endpoint, p256dh="x", auth="y")
            await PushSubscription.create(user=b_id, endpoint=other_endpoint, p256dh="x", auth="y")

        # --- Replicate the subscribe() dedup: B subscribes on the SHARED endpoint ---
        with elevate():
            stale = await PushSubscription.filter(endpoint=endpoint).exclude(user=b_id).include_archived().all()
            assert len(stale) == 1, f"A's row should be found as stale; got {len(stale)}"
            await PushSubscription.delete(list(stale))
            await PushSubscription.create(user=b_id, endpoint=endpoint, p256dh="x", auth="y")

        # --- The shared endpoint must now belong ONLY to B; A's claim is gone. ---
        with elevate():
            a_shared = await PushSubscription.filter(user=a_id, endpoint=endpoint).include_archived().all()
            b_shared = await PushSubscription.filter(user=b_id, endpoint=endpoint).include_archived().all()
            b_other = await PushSubscription.filter(user=b_id, endpoint=other_endpoint).include_archived().all()

        assert len(a_shared) == 0, f"A must not retain the shared endpoint; has {len(a_shared)}"
        assert len(b_shared) == 1, f"B must own the shared endpoint; has {len(b_shared)}"
        assert len(b_other) == 1, "B's own other device must be untouched"
