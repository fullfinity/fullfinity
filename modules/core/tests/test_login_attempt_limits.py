# SPDX-License-Identifier: Apache-2.0
"""Sign-in guessing is bounded: the password per account and per client address, the second
factor per account, and a TOTP code works once.

Before: /auth/authenticate counted nothing, and a pending 2FA token allowed unlimited tries at
a six-digit code for five minutes — renewable with the password alone.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k LoginAttemptLimits
"""
from unittest import mock

from fastapi import HTTPException
from fullfinity.engine.passwords import hash_password
from starlette.requests import Request

from fullfinity.engine import totp
from fullfinity.engine.api import auth
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase


def _request(address="203.0.113.7"):
    return Request({"type": "http", "method": "POST", "path": "/auth/authenticate",
                    "query_string": b"", "headers": [], "client": (address, 1234)})


class TestLoginAttemptLimits(TestCase):
    async def setUp(self):
        await super().setUp()
        self._altcha = mock.patch.object(auth, "_require_altcha", lambda payload: None)
        self._altcha.start()
        self.addCleanup(self._altcha.stop)
        await self.env.valstore("auth").clear()
        self.addCleanup(self.env.valstore("auth").clear)
        self.email = "limits@example.com"
        with elevate():
            self.user = (await get_model("User").create(
                name="Limits", email=self.email, hashed_password=hash_password("right-password")))[0]

    async def _login(self, password, address="203.0.113.7", email=None):
        return await auth.authenticate(
            auth.UserAuth(email=email or self.email, password=password), _request(address))

    async def _status(self, coro):
        try:
            await coro
        except HTTPException as exc:
            return exc.status_code
        return 200

    async def test_an_account_locks_after_repeated_wrong_passwords(self):
        for _ in range(auth.PASSWORD_FAILURES_PER_ACCOUNT):
            self.assertEqual(await self._status(self._login("wrong")), 401)
        # The right password is refused too while locked — otherwise the lock only slows a
        # guesser down instead of stopping them learning which guess was right.
        self.assertEqual(await self._status(self._login("right-password")), 429)

    async def test_spreading_guesses_over_addresses_does_not_reset_the_account(self):
        for i in range(auth.PASSWORD_FAILURES_PER_ACCOUNT):
            await self._status(self._login("wrong", address=f"198.51.100.{i}"))
        self.assertEqual(await self._status(self._login("right-password", address="192.0.2.1")), 429)

    async def test_one_address_cannot_walk_many_accounts(self):
        for i in range(auth.PASSWORD_FAILURES_PER_ADDRESS):
            await self._status(self._login("wrong", email=f"nobody{i}@example.com"))
        self.assertEqual(await self._status(self._login("right-password")), 429)
        self.assertEqual(await self._status(self._login("right-password", address="192.0.2.9")), 200)

    async def test_an_unknown_address_counts_like_a_wrong_password(self):
        for _ in range(auth.PASSWORD_FAILURES_PER_ACCOUNT):
            self.assertEqual(await self._status(self._login("x", email="ghost@example.com")), 401)
        self.assertEqual(await self._status(self._login("x", email="ghost@example.com")), 429)

    async def _enable_2fa(self):
        secret = totp.generate_secret()
        with elevate():
            await self.user.update(totp_secret=secret, totp_enabled=True)
        return secret, auth.create_2fa_pending_token(self.user.id, self.env.db_name)

    async def _verify(self, code, pending):
        return await auth.twofa_verify(_request(), auth.TwoFAVerify(code=code, pending_token=pending))

    async def test_the_second_factor_locks_after_repeated_wrong_codes(self):
        secret, pending = await self._enable_2fa()
        for _ in range(auth.SECOND_FACTOR_FAILURES_PER_ACCOUNT):
            self.assertEqual(await self._status(self._verify("000000" if totp.totp_now(secret) != "000000" else "111111", pending)), 401)
        # A fresh pending token (the password again) does not reset it, and the right code is
        # refused while locked.
        fresh = auth.create_2fa_pending_token(self.user.id, self.env.db_name)
        self.assertEqual(await self._status(self._verify(totp.totp_now(secret), fresh)), 429)

    async def test_a_code_works_once(self):
        secret, pending = await self._enable_2fa()
        code = totp.totp_now(secret)
        self.assertEqual(await self._status(self._verify(code, pending)), 200)
        self.assertEqual(await self._status(self._verify(code, pending)), 401)

    async def test_an_unknown_address_costs_a_hash_check_too(self):
        """Skipping bcrypt for an unknown address answered faster, which told a stopwatch
        which addresses have accounts."""
        calls = []
        real = auth.verify_password

        def counting(password, hashed):
            calls.append(hashed)
            return real(password, hashed)

        with mock.patch.object(auth, "verify_password", counting):
            await self._status(self._login("x", email="ghost@example.com"))
        self.assertEqual(len(calls), 1, "no hash was checked for an unknown address")

    async def test_reset_requests_are_limited_and_answer_the_same(self):
        sent = []
        User = get_model("User")

        async def fake_reset(user_self):
            sent.append(user_self.id)

        with mock.patch.object(User, "reset_password", fake_reset):
            answers = set()
            for _ in range(auth.RESET_REQUESTS_PER_ACCOUNT + 2):
                result = await auth.request_password_reset(
                    auth.PasswordResetRequest(email=self.email), _request())
                answers.add(result["message"])
        self.assertEqual(len(sent), auth.RESET_REQUESTS_PER_ACCOUNT)
        self.assertEqual(len(answers), 1, "an over-limit request answered differently")
