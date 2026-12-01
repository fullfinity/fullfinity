# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A technician's live position reaches dispatchers only, and only the technician sends it.

`ping_location` broadcast to every socket of the database — portal customers' open tabs
included — and accepted positions for any shared order from any user.

Run with:
    ./fullfinity-server -c config.yaml test --module field_service -k LiveLocationAudience
"""
from unittest import mock

from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.testing import TestCase


class TestLiveLocationAudience(TestCase):
    async def setUp(self):
        self.Order = get_model("FieldServiceOrder")
        self.env.valstore("field_service")
        await self.env.valstore("field_service").clear()
        self.addCleanup(self.env.valstore("field_service").clear)
        self.tech = await self.role_user("field_service_onsite_group")
        self.dispatcher = await self.role_user("field_service_user_group")
        self.portal = await self.role_user("core_portal")
        await self.env.valstore("field_service").set(
            "share:4242", {"technician_id": self.tech.id, "order": "FS-T"}, ttl=600)

    async def test_only_dispatchers_receive_positions(self):
        sent = []

        async def fake_publish(tokens, message):
            sent.append((list(tokens), message))

        online = [self.tech.id, self.dispatcher.id, self.portal.id]
        tokens = {uid: f"tok-{uid}" for uid in online}

        async def fake_tokens(uid):
            return [tokens[uid]] if uid in tokens else []

        self.act_as(self.tech)
        with mock.patch("fullfinity.engine.websocket.publish_to_tokens", fake_publish), \
                mock.patch("fullfinity.engine.websocket.online_user_ids", mock.AsyncMock(return_value=online)), \
                mock.patch("fullfinity.engine.websocket.get_user_tokens", fake_tokens):
            result = await self.Order.ping_location(4242, 1.5, 2.5)

        self.assertTrue(result["active"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], [f"tok-{self.dispatcher.id}"])

    async def test_another_user_cannot_move_the_pin(self):
        self.act_as(self.dispatcher)
        with self.assertRaises(AccessError):
            await self.Order.ping_location(4242, 9.9, 9.9)
