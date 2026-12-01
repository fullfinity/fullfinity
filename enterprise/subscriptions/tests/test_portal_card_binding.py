# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The portal's update-card return completes only the session opened for that subscription.

The return URL carries the setup-session reference, which the customer controls; the route
accepted any one, so a session opened for someone else — whose saved card would then be billed for
this subscription — was taken as this subscription's card.

Run: ./fullfinity-server -c config.yaml test --module subscriptions -k portal_card_binding
"""
import uuid
from types import SimpleNamespace
from unittest import mock

from fullfinity.engine.base import get_model
from fullfinity.enterprise.subscriptions.routes.subscription_portal import SubscriptionPortalController
from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class _Gateway:
    def __init__(self, record):
        self.record, self.id = record, record.id
        self.token_reference = f"pm_{uuid.uuid4().hex[:10]}"

    async def create_setup_session(self, contact, company, return_url, cancel_url=None):
        return {"redirect_url": "https://gateway.test/setup", "reference": "cs_opened_here"}

    async def finalize_setup_session(self, session_reference, contact, company):
        return {"token_reference": self.token_reference, "payment_method_type": "card"}

    async def open_card_setup(self, *args, **kwargs):
        return await type(self.record).open_card_setup(self, *args, **kwargs)

    async def complete_card_setup(self, *args, **kwargs):
        return await type(self.record).complete_card_setup(self, *args, **kwargs)


class TestPortalCardBinding(SubscriptionTestBase):
    async def _return(self, sub, session_id, gateway):
        controller = SubscriptionPortalController.__new__(SubscriptionPortalController)
        request = SimpleNamespace(query_params={"session_id": session_id})

        async def scoped(record_id, action_name):
            return sub

        async def resolve(company):
            return gateway

        with mock.patch.object(controller, "_get_scoped_subscription", scoped), \
                mock.patch.object(controller, "_resolve_tokenizing_integration", resolve):
            await controller.subscription_card_return(request, sub.id)
        return await get_model("Subscription").filter(id=sub.id).first()

    async def _gateway(self):
        record = (await get_model("Integration").create(
            name=f"Gateway {uuid.uuid4().hex[:6]}", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"),
            enabled=True))[0]
        return _Gateway(record)

    async def test_a_session_not_opened_here_is_refused(self):
        sub = await self._make_sub()
        sub = await self._return(sub, "cs_someone_elses", await self._gateway())
        self.assertFalse(sub.payment_token_id)

    async def test_the_session_opened_here_attaches_once(self):
        sub = await self._make_sub()
        gateway = await self._gateway()
        await sub.fetch_related("contact", "company")
        await gateway.open_card_setup(f"subscription:{sub.id}", sub.contact, sub.company,
                                      return_url="https://x/return")
        sub = await self._return(sub, "cs_opened_here", gateway)
        self.assertTrue(sub.payment_token_id)
