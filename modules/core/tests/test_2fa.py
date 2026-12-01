# SPDX-License-Identifier: Apache-2.0
"""Two-factor auth — TOTP correctness, backup-code single-use, and the login challenge gate."""

import time

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model
from fullfinity.engine import totp


class TotpTest(TestCase):
    def test_generate_and_verify_roundtrip(self):
        secret = totp.generate_secret()
        code = totp.totp_now(secret)
        assert totp.verify_totp(secret, code) is True
        assert totp.verify_totp(secret, "000000") is False or code == "000000"
        assert totp.verify_totp(secret, "") is False
        assert totp.verify_totp("", code) is False

    def test_clock_skew_window(self):
        secret = totp.generate_secret()
        now = time.time()
        prev = totp.totp_now(secret, at=now - 30)  # one step back
        nxt = totp.totp_now(secret, at=now + 30)  # one step forward
        assert totp.verify_totp(secret, prev, at=now) is True
        assert totp.verify_totp(secret, nxt, at=now) is True
        far = totp.totp_now(secret, at=now - 300)
        assert totp.verify_totp(secret, far, at=now) is False

    def test_provisioning_uri_and_backup_codes(self):
        secret = totp.generate_secret()
        uri = totp.provisioning_uri(secret, "user@example.com", issuer="Fullfinity")
        assert uri.startswith("otpauth://totp/") and secret in uri and "issuer=Fullfinity" in uri
        codes = totp.generate_backup_codes(10)
        assert len(codes) == 10 and len(set(codes)) == 10


class BackupCodeTest(TestCase):
    def test_single_use_consumption(self):
        from fullfinity.engine.passwords import hash_password
        from fullfinity.engine.api.auth import _consume_backup_code

        plain = ["aaaa-bbbb", "cccc-dddd"]

        class _U:
            backup_codes = [hash_password(c) for c in plain]

        user = _U()
        matched, remaining = _consume_backup_code(user, "aaaa-bbbb")
        assert matched is True and len(remaining) == 1
        # The consumed code no longer matches the remaining set.
        user.backup_codes = remaining
        matched2, _ = _consume_backup_code(user, "aaaa-bbbb")
        assert matched2 is False
        # The other code still works.
        matched3, remaining3 = _consume_backup_code(user, "cccc-dddd")
        assert matched3 is True and remaining3 == []


class LoginChallengeTest(TestCase):
    async def test_org_requires_2fa_reads_company_config(self):
        from fullfinity.engine.api.auth import _org_requires_2fa
        from fullfinity.engine.base import elevate

        User = get_model("User")
        # A normal (non-system) user; default_company exists from install.
        with elevate():
            user = await User.create(name="Tfa User", email="tfa@example.com", hashed_password="x")
        assert await _org_requires_2fa(user) is False
        with elevate():
            await get_model("CompanyConfig").set_value("require_2fa", True, user.default_company_id)
        assert await _org_requires_2fa(user) is True

    async def test_no_account_is_exempt_by_id(self):
        """A company that requires two-factor requires it of its administrator too: the
        requirement sends them to set one up, it never locks them out. (Ids 1-4 used to be
        exempt — the built-in accounts — and any error reading the policy read as "off".)"""
        from fullfinity.engine.api.auth import _org_requires_2fa
        from fullfinity.engine.base import elevate

        admin = await self.ensure_admin_user()
        with elevate():
            await get_model("CompanyConfig").set_value("require_2fa", True, admin.default_company_id)

        class _LowId:
            id = 2
            default_company_id = admin.default_company_id

        assert await _org_requires_2fa(admin) is True
        assert await _org_requires_2fa(_LowId()) is True

    def test_pending_token_roundtrip(self):
        from fullfinity.engine.api.auth import create_2fa_pending_token, validate_2fa_pending_token

        token = create_2fa_pending_token(7, self.env.db_name)
        # validate resolves the user id when the db matches the active env.
        assert validate_2fa_pending_token(token) == 7
        assert validate_2fa_pending_token("garbage") is None


class TwoFactorCannotBeReplacedWithThePasswordAlone(TestCase):
    """A pending token proves only the password. /auth/2fa/setup accepted it and overwrote an
    ENABLED secret, so a stolen password could enroll a fresh authenticator and finish the
    login through /2fa/verify — the second factor bypassed."""

    async def test_setup_refuses_a_user_whose_2fa_is_on(self):
        from fastapi import HTTPException
        from starlette.requests import Request

        from fullfinity.engine.api.auth import TwoFASetup, create_2fa_pending_token, twofa_setup
        from fullfinity.engine.base import elevate, get_model
        from fullfinity.engine.totp import generate_secret

        user = await self.ensure_admin_user()
        original = generate_secret()
        with elevate():
            await user.update(totp_secret=original, totp_enabled=True)
        token = create_2fa_pending_token(user.id, self.env.db_name)
        request = Request({"type": "http", "method": "POST", "path": "/auth/2fa/setup",
                           "query_string": b"", "headers": []})

        with self.assertRaises(HTTPException) as caught:
            await twofa_setup(request, TwoFASetup(pending_token=token))
        self.assertEqual(caught.exception.status_code, 409)
        with elevate():
            fresh = await get_model("User").filter(id=user.id).first()
        self.assertEqual(fresh.totp_secret, original, "the enrolled secret was replaced")
