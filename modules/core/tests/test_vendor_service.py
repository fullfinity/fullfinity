# SPDX-License-Identifier: Apache-2.0
"""Calls to our own services carry the install's licence, attached by the engine — never by
the module making the call — and an unlicensed install is refused before anything is sent.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k vendor_service
"""

import json
from unittest import mock

import httpx

from fullfinity.engine import vendor_service
from fullfinity.engine.testing import TestCase

PROOF = {"kind": "installation", "token": "tok", "node_ref": "n", "config_seed": "s"}


class VendorServiceTest(TestCase):
    async def test_the_licence_rides_on_every_call(self):
        sent = []

        def server(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})

        with mock.patch.object(vendor_service, "licence_proof", mock.AsyncMock(return_value=PROOF)):
            answer = await vendor_service.post("/api/x", {"a": 1}, transport=httpx.MockTransport(server))
            reference = await vendor_service.licence_reference()
        self.assertEqual(answer, {"ok": True})
        self.assertEqual(sent, [{"a": 1, "licence": PROOF}])
        self.assertEqual(len(reference), 64)

    async def test_a_refusal_keeps_the_services_code(self):
        def server(request):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "expired"})

        with mock.patch.object(vendor_service, "licence_proof", mock.AsyncMock(return_value=PROOF)):
            with self.assertRaises(vendor_service.VendorServiceError) as raised:
                await vendor_service.post("/api/x", {}, transport=httpx.MockTransport(server))
        self.assertEqual((raised.exception.error, raised.exception.status_code), ("invalid_grant", 400))

    async def test_an_unlicensed_install_sends_nothing(self):
        sent = []
        with mock.patch.object(vendor_service, "licence_proof", mock.AsyncMock(return_value=None)):
            with self.assertRaises(vendor_service.VendorServiceError) as raised:
                await vendor_service.post("/api/x", {}, transport=httpx.MockTransport(lambda r: sent.append(r)))
        self.assertEqual((raised.exception.error, sent), ("unlicensed", []))
