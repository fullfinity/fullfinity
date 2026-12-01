# SPDX-License-Identifier: Apache-2.0
"""No test reaches a paid AI provider — through its SDK or a plain HTTP request.

The run refused the Anthropic SDK's clients only. Website translation calls the provider's API
with httpx, and the role crawl pressing Translate sent real, billed requests (it surfaced only
because the account was out of credit). The refusal is at the network transport, for any client
— so a test that answers through `httpx.MockTransport` is left alone: it reaches no network.

Run: ./fullfinity-server -c config.yaml test --module core -k test_paid_ai_hosts_refused
"""
import httpx

from fullfinity.engine.testing import PAID_AI_HOSTS, TestCase


def _answering(request):
    return httpx.Response(200, json={"ok": True})


class TestPaidAiHostsRefused(TestCase):
    async def test_a_real_request_to_a_provider_is_refused(self):
        for host in sorted(PAID_AI_HOSTS):
            async with httpx.AsyncClient() as client:
                with self.assertRaises(AssertionError) as caught:
                    await client.post(f"https://{host}/v1/messages", json={})
            self.assertTrue(str(caught.exception).startswith("A test constructed a real"))
            with httpx.Client() as client:
                with self.assertRaises(AssertionError):
                    client.post(f"https://{host}/v1/messages", json={})

    async def test_a_mocked_request_to_a_provider_is_answered(self):
        for host in sorted(PAID_AI_HOSTS):
            async with httpx.AsyncClient(transport=httpx.MockTransport(_answering)) as client:
                response = await client.post(f"https://{host}/v1/messages", json={})
            self.assertEqual(response.json(), {"ok": True})
            with httpx.Client(transport=httpx.MockTransport(_answering)) as client:
                self.assertEqual(client.post(f"https://{host}/v1/messages", json={}).json(),
                                 {"ok": True})
