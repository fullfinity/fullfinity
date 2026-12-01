# SPDX-License-Identifier: Apache-2.0
"""Throwaway email addresses are refused at signup — one answer, and DeBounce behind it.

A throwaway inbox (mailinator, yopmail and the thousands like them) is how a scammer opens an
account or farms a demo they never answer for. There used to be two hand-kept lists, one per
signup, with nothing past them. Now every signup asks `is_throwaway_email`: a known-domain list,
then DeBounce when the server has a DEBOUNCE_KEY.

What is pinned:
- only DeBounce's DISPOSABLE verdict (result code 3) refuses — a bouncing or unknown address is a
  real business's problem, not a scammer's tell;
- the service failing (outage, bad key, no credits) never refuses a real customer;
- a verdict is remembered per domain, so a run of signups from one domain costs one lookup;
- the self-registration form refuses one, and limits signups per network.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_email_screening
"""
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from fullfinity.engine import email_screening
from fullfinity.engine.api import auth
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# Held before any test patches the name the screening module looks up.
_RealAsyncClient = httpx.AsyncClient


def _answer(code="5", status=200, success="1", error=None):
    body = {"debounce": {"email": "x", "code": code, "result": "Safe to Send"}, "success": success}
    if error:
        body = {"debounce": {"error": error, "code": "0"}, "success": "0"}
    return status, body


class _Service:
    """Stands in for api.debounce.io: records each request, answers what the test scripts."""

    def __init__(self, status_code=200, body=None, fail=False):
        self.requests = []
        self.status_code, self.body, self.fail = status_code, body, fail

    def client(self, *args, **kwargs):
        def handle(request):
            self.requests.append(request)
            if self.fail:
                raise httpx.ConnectTimeout("timed out", request=request)
            return httpx.Response(self.status_code, json=self.body)

        return _RealAsyncClient(transport=httpx.MockTransport(handle))


class TestEmailScreening(TestCase):
    async def setUp(self):
        await super().setUp()
        email_screening._verdicts.clear()

    async def _screen(self, email, service, key="test-key"):
        with patch.object(email_screening, "get_config",
                          lambda name, default=None: key if name == "DEBOUNCE_KEY" else default), \
                patch.object(email_screening, "_service_enabled", True), \
                patch.object(email_screening.httpx, "AsyncClient", service.client):
            return await email_screening.is_throwaway_email(email)

    async def test_a_known_throwaway_domain_is_refused_without_asking(self):
        service = _Service(*_answer("5"))
        self.assertTrue(await self._screen("bot@mailinator.com", service))
        self.assertTrue(await self._screen("bot@yopmail.com", service, key=None))
        self.assertEqual(service.requests, [])

    async def test_without_a_key_only_the_list_answers(self):
        service = _Service(*_answer("3"))
        self.assertFalse(await self._screen("bot@new-throwaway.example", service, key=None))
        self.assertEqual(service.requests, [])

    async def test_debounces_disposable_verdict_refuses(self):
        service = _Service(*_answer("3"))
        self.assertTrue(await self._screen("bot@new-throwaway.example", service))
        request = service.requests[0]
        self.assertEqual(request.url.host, "api.debounce.io")
        self.assertEqual(request.url.params["email"], "bot@new-throwaway.example")
        self.assertEqual(request.url.params["api"], "test-key")

    async def test_only_disposable_refuses(self):
        # Deliverable, invalid (bounces), unknown, accept-all, spam trap: not a throwaway.
        for code in ("5", "6", "7", "4", "2", "1"):
            email_screening._verdicts.clear()
            service = _Service(*_answer(code))
            self.assertFalse(await self._screen(f"person@real-{code}.example", service),
                             f"code {code} refused a real address")

    async def test_the_service_failing_never_refuses(self):
        for service in (_Service(fail=True),
                        _Service(*_answer(status=401, error="Wrong API")),
                        _Service(*_answer(status=402, error="Credits Low")),
                        _Service(*_answer(status=429, error="Maximum concurrent calls reached"))):
            email_screening._verdicts.clear()
            self.assertFalse(await self._screen("person@company.example", service))
            # And a failure is not remembered as an answer.
            self.assertNotIn("company.example", email_screening._verdicts)

    async def test_a_domain_is_asked_about_once(self):
        service = _Service(*_answer("5"))
        for name in ("ann", "bob", "cat"):
            self.assertFalse(await self._screen(f"{name}@gmail.com", service))
        self.assertEqual(len(service.requests), 1)

        throwaway = _Service(*_answer("3"))
        self.assertTrue(await self._screen("a@burner.example", throwaway))
        self.assertTrue(await self._screen("b@burner.example", throwaway))
        self.assertEqual(len(throwaway.requests), 1)


class TestSelfRegistrationScreening(TestCase):
    async def setUp(self):
        await super().setUp()
        Params = get_model("Params")
        existing = await Params.filter(name="allow_signup").first()
        if existing:
            await existing.update(value="True")
        else:
            await Params.create(name="allow_signup", value="True")

    async def _sign_up(self, email, peer=None):
        request = SimpleNamespace(headers={}, client=SimpleNamespace(host=peer) if peer else None)
        with patch.object(auth, "_require_altcha", lambda payload: None):
            return await auth.create_user(auth.UserAuth(email=email, password="s3cret-pass"), request=request)

    async def test_a_throwaway_address_gets_no_login(self):
        with self.assertRaises(HTTPException):
            await self._sign_up("bot@mailinator.com")
        self.assertIsNone(await get_model("User").filter(email="bot@mailinator.com").first())

    async def test_one_network_is_limited(self):
        import uuid

        peer = f"203.0.113.{uuid.uuid4().int % 250 + 1}"
        for i in range(auth.SIGNUPS_PER_ADDRESS):
            await self._sign_up(f"person{i}_{uuid.uuid4().hex[:6]}@example.com", peer=peer)
        with self.assertRaises(HTTPException) as caught:
            await self._sign_up(f"one_more_{uuid.uuid4().hex[:6]}@example.com", peer=peer)
        self.assertEqual(caught.exception.status_code, 429)


class TestNoServiceCallsFromATestRun(TestCase):
    async def test_the_test_runner_switches_the_service_off(self):
        # A developer's config may carry a real DEBOUNCE_KEY; the suite must not spend it.
        self.assertFalse(email_screening._service_enabled)
        service = _Service(*_answer("3"))
        with patch.object(email_screening, "get_config",
                          lambda name, default=None: "real-key" if name == "DEBOUNCE_KEY" else default), \
                patch.object(email_screening.httpx, "AsyncClient", service.client):
            self.assertFalse(await email_screening.is_throwaway_email("x@unknown-domain.example"))
        self.assertEqual(service.requests, [])
