# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The public signing routes cannot be abused.

- **Verification code:** five wrong guesses burn the code (it was unlimited — six digits in
  ten minutes is brute-forceable); requesting codes is rate-limited per link (it was an
  unlimited mail cannon at the signer's inbox); the comparison is constant-time.
- **Decline:** only while the request is out for signature, and only by a signer who has not
  signed — a completed, cancelled or expired request could be flipped to Declined.
- **Audit IP:** the signer's address comes from the connection, never from a client-written
  `X-Forwarded-For`, because it is recorded in the legal audit trail.

Run with:
    ./fullfinity-server -c config.yaml test --module esignature -k test_signing_route_security
"""
from types import SimpleNamespace
from unittest import mock

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.esignature.models import signature_request as sr_module
from fullfinity.enterprise.esignature.tests.test_signed_documents_private import (
    build_request,
    company_for,
    sign_as,
)


async def _no_mail(*args, **kwargs):
    return None


# The limits under test, stated here rather than read off the module, so the test pins the
# promise (five guesses, five codes an hour) instead of whatever the constant drifts to.
MAX_GUESSES = 5
MAX_SENDS = 5


class VerificationCodeLimits(TestCase):
    async def setUp(self):
        self.company = await company_for(self.env)
        self.store = self.env.valstore("esignature")
        patch = mock.patch.object(get_model("EmailMessage"), "queue_email", _no_mail)
        patch.start()
        self.addCleanup(patch.stop)

    async def _signer(self):
        req, (signer,) = await build_request(self.company)
        token = signer.access_token

        async def _cleanup():
            await self.store.delete(f"otp:{token}", f"otp_fail:{token}", f"otp_sends:{token}")

        self.addCleanup(_cleanup)
        return req, signer

    async def test_five_wrong_guesses_burn_the_code(self):
        req, signer = await self._signer()
        await req.send_otp(signer)
        code = await self.store.get(f"otp:{signer.access_token}")
        wrong = f"{(int(code) + 1) % 1000000:06d}"
        for _ in range(MAX_GUESSES):
            self.assertFalse(await req.verify_otp(signer, wrong))
        self.assertFalse(
            await req.verify_otp(signer, code),
            "the right code still worked after five wrong guesses — the code is brute-forceable",
        )
        signer = await get_model("SignatureSigner").filter(id=signer.id).first()
        self.assertFalse(signer.otp_verified)

    async def test_a_fresh_code_works_after_a_few_wrong_guesses(self):
        req, signer = await self._signer()
        await req.send_otp(signer)
        code = await self.store.get(f"otp:{signer.access_token}")
        wrong = f"{(int(code) + 1) % 1000000:06d}"
        for _ in range(MAX_GUESSES - 1):
            self.assertFalse(await req.verify_otp(signer, wrong))
        self.assertTrue(await req.verify_otp(signer, code))

    async def test_requesting_codes_is_rate_limited(self):
        req, signer = await self._signer()
        for _ in range(MAX_SENDS):
            await req.send_otp(signer)
        with self.assertRaises(UserError):
            await req.send_otp(signer)

    async def test_comparison_is_constant_time(self):
        req, signer = await self._signer()
        await req.send_otp(signer)
        code = await self.store.get(f"otp:{signer.access_token}")
        with mock.patch.object(
            sr_module.hmac, "compare_digest", wraps=sr_module.hmac.compare_digest
        ) as compare:
            self.assertTrue(await req.verify_otp(signer, code))
        self.assertTrue(compare.called, "the code is compared with a short-circuiting ==")


class DeclineIsGuarded(TestCase):
    async def setUp(self):
        self.company = await company_for(self.env)
        patch = mock.patch.object(get_model("EmailMessage"), "queue_email", _no_mail)
        patch.start()
        self.addCleanup(patch.stop)

    async def _reload(self, req):
        return await get_model("SignatureRequest").filter(id=req.id).first()

    async def test_a_completed_request_cannot_be_declined(self):
        req, (signer,) = await build_request(self.company)
        req = await sign_as(req, signer)
        self.assertEqual(req.state, "Completed")
        with self.assertRaises(UserError):
            await req.decline(signer, reason="changed my mind")
        self.assertEqual((await self._reload(req)).state, "Completed")

    async def test_cancelled_or_expired_requests_cannot_be_declined(self):
        for state in ("Cancelled", "Expired"):
            req, (signer,) = await build_request(self.company)
            await req.update(state=state)
            req = await self._reload(req)
            with self.assertRaises(UserError):
                await req.decline(signer)
            self.assertEqual((await self._reload(req)).state, state)

    async def test_a_signer_who_signed_cannot_decline(self):
        req, (first, second) = await build_request(self.company, signers=2)
        req = await sign_as(req, first)
        self.assertEqual(req.state, "Partially Signed")
        first = await get_model("SignatureSigner").filter(id=first.id).first()
        with self.assertRaises(UserError):
            await req.decline(first)
        self.assertEqual((await self._reload(req)).state, "Partially Signed")

    async def test_an_open_signer_can_still_decline(self):
        req, (first, second) = await build_request(self.company, signers=2)
        req = await sign_as(req, first)
        second = await get_model("SignatureSigner").filter(id=second.id).first()
        await req.decline(second, reason="terms")
        self.assertEqual((await self._reload(req)).state, "Declined")


class AuditIpIsNotClientWritten(TestCase):
    def test_forwarded_for_header_is_ignored(self):
        from fullfinity.engine.base import client_ip as _client_ip

        request = SimpleNamespace(
            headers={"x-forwarded-for": "6.6.6.6, 10.0.0.1"},
            client=SimpleNamespace(host="203.0.113.9"),
        )
        self.assertEqual(
            _client_ip(request), "203.0.113.9",
            "a client-written X-Forwarded-For was recorded in the legal audit trail",
        )
