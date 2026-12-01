# SPDX-License-Identifier: Apache-2.0
"""The daily licence check-in — what it keeps, what it deletes, and what it records.

The branch that matters is the difference between a REVOKED licence and a DUPLICATE one. Both
arrive as `valid: false`, and the original code deleted the token on either. For a revocation that
is right. For a duplicate it is unrecoverable: activation refuses a second node ref, so a customer
who then does exactly what we asked — shut down the other installation — would have no token left
to validate and no way to re-activate.

Also pinned here: the stamp that the no-contact window measures from is written ONLY on a
successful check-in. It must never be written optimistically, or an install that has never reached
the licence server would start a countdown it has no way to stop.
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    """Stands in for httpx.AsyncClient. `refresh_license` imports httpx inside the function, so
    the import resolves through sys.modules at call time and this substitution is seen."""

    def __init__(self, payload=None, error=None):
        self._payload = payload
        self._error = error
        self.sent = None

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, **kwargs):
        self.sent = json
        if self._error:
            raise self._error
        return _FakeResponse(self._payload)


class LicenseRefreshTests(TestCase):
    async def setUp(self):
        self.Params = get_model("Params")
        self.Module = get_model("Module")
        await self._set("_sys_node_ref", "node-under-test")
        await self._set("_sys_config_token", "token.original")

    async def _set(self, name, value):
        existing = await self.Params.filter(name=name).first()
        if existing:
            await existing.update(value=value)
        else:
            await self.Params.create(name=name, value=value)

    async def _get(self, name):
        row = await self.Params.filter(name=name).first()
        return row.value if row else None

    async def _refresh(self, payload=None, error=None):
        import sys
        import types

        fake = _FakeClient(payload=payload, error=error)
        stub = types.ModuleType("httpx")
        stub.AsyncClient = fake
        stub.RequestError = Exception
        original = sys.modules.get("httpx")
        sys.modules["httpx"] = stub
        try:
            await self.Module.refresh_license()
        finally:
            if original is not None:
                sys.modules["httpx"] = original
            else:
                del sys.modules["httpx"]
        return fake

    # ------------------------------------------------------------------ success

    async def test_successful_check_in_stores_the_token_and_stamps_the_time(self):
        await self._refresh({"valid": True, "_configToken": "token.renewed"})

        self.assertEqual(await self._get("_sys_config_token"), "token.renewed")
        stamp = await self._get("_sys_license_validated_at")
        self.assertTrue(stamp, "a successful check-in must record when contact last worked")
        self.assertTrue(int(stamp) > 0)

    async def test_the_installation_reports_which_install_it_is(self):
        fake = await self._refresh({"valid": True})

        self.assertEqual(fake.sent["_nodeRef"], "node-under-test")
        self.assertIn("_instanceId", fake.sent)
        self.assertTrue(fake.sent["_instanceId"], "the instance id is what distinguishes a clone")

    async def test_a_reported_duplicate_deadline_is_stored_for_the_banner(self):
        await self._refresh({"valid": True, "_duplicateUntil": 2000000000})

        self.assertEqual(await self._get("_sys_license_duplicate_until"), "2000000000")

    async def test_a_cleared_duplicate_removes_the_deadline(self):
        await self._set("_sys_license_duplicate_until", "2000000000")

        await self._refresh({"valid": True})

        self.assertIsNone(
            await self._get("_sys_license_duplicate_until"),
            "once the server stops reporting a duplicate the banner must stop warning",
        )

    # ------------------------------------------------------------------ refusal

    async def test_a_duplicate_refusal_keeps_the_token(self):
        """The whole reason `reason` exists. Deleting here would be unrecoverable — activation
        refuses a second node ref, so the customer could not re-activate after fixing it."""
        await self._refresh({"valid": False, "reason": "duplicate", "error": "in use elsewhere"})

        self.assertEqual(await self._get("_sys_config_token"), "token.original")
        self.assertEqual(await self._get("_sys_license_duplicate_blocked"), "1")

    async def test_a_revocation_deletes_the_token(self):
        await self._refresh({"valid": False, "reason": "revoked", "error": "License revoked"})

        self.assertIsNone(await self._get("_sys_config_token"))

    async def test_an_expiry_keeps_the_token_for_the_grace(self):
        """An expired key is run out by the engine's own grace; deleting it on the first daily
        check — what any non-duplicate refusal used to do — cut the grace to a day, and lost the
        binding a renewal needs."""
        await self._refresh({"valid": False, "reason": "expired", "error": "License expired"})
        self.assertEqual(await self._get("_sys_config_token"), "token.original")

    async def test_a_refusal_without_a_reason_keeps_the_token(self):
        """What an older licence server answers for an expired key: no reason. Only an explicit
        revocation may take a customer's licence away."""
        await self._refresh({"valid": False, "error": "License expired"})
        self.assertEqual(await self._get("_sys_config_token"), "token.original")

    async def test_recovering_from_a_duplicate_clears_the_block(self):
        await self._refresh({"valid": False, "reason": "duplicate"})
        self.assertEqual(await self._get("_sys_license_duplicate_blocked"), "1")

        await self._refresh({"valid": True})

        self.assertIsNone(
            await self._get("_sys_license_duplicate_blocked"),
            "resolving the duplicate must restore the installation on the next check-in",
        )

    # ------------------------------------------------------------------ offline

    async def test_an_unreachable_server_changes_nothing(self):
        """Fail soft. An outage on our side, or a customer's firewall, must not touch entitlement —
        the no-contact window is what eventually acts, and it is measured in weeks."""
        await self._refresh(error=OSError("connection refused"))

        self.assertEqual(await self._get("_sys_config_token"), "token.original")
        self.assertIsNone(
            await self._get("_sys_license_validated_at"),
            "an unsuccessful check-in must not be recorded as contact",
        )

    async def test_an_unactivated_install_does_nothing_at_all(self):
        token = await self.Params.filter(name="_sys_config_token").first()
        await token.delete()

        fake = await self._refresh({"valid": True})

        self.assertIsNone(fake.sent, "an install with no token must not call the licence server")
        self.assertIsNone(await self._get("_sys_license_validated_at"))


class PartnerKeyRefreshTests(LicenseRefreshTests):
    """A partner key checks in differently, and renews itself.

    It lives in the same param as a customer token — activated on the same screen, never in a
    config file — so which check-in to make is decided by what the token IS. That storage choice is
    also what makes renewal possible: `params` is writable, so the key rolls forward before it
    expires. A key in a config file could only be replaced by hand, by every partner, forever.

    The verifier is stubbed here because a genuine partner token must be signed by the key compiled
    into the engine, which the test suite has no access to. What is under test is the branch and
    what it stores, not the signature — that is covered where the signing key exists.
    """

    def _as_partner_token(self, is_partner=True):
        """Make the stored token read as a partner key (or not)."""
        from fullfinity.engine.licensing import check

        original = check._verify_partner_token
        check._verify_partner_token = (
            (lambda token, check_expiry=True, **kw: {"partner": "ref-1", "e": 99999999999, "i": 5})
            if is_partner
            else (lambda token, check_expiry=True, **kw: None)
        )
        self.addCleanup(lambda: setattr(check, "_verify_partner_token", original))

    async def test_a_partner_key_checks_in_on_the_partner_endpoint(self):
        self._as_partner_token()

        fake = await self._refresh({"valid": True})

        self.assertIn("_configToken", fake.sent)
        self.assertNotIn("_nodeRef", fake.sent, "a partner key binds to no installation")
        self.assertIn("_instanceId", fake.sent)

    async def test_a_renewed_key_is_stored(self):
        """The point of keeping it in params. Without this a short expiry would mean every partner
        pasting a new key by hand, forever."""
        self._as_partner_token()

        await self._refresh({"valid": True, "_configToken": "token.renewed"})

        self.assertEqual(await self._get("_sys_config_token"), "token.renewed")
        self.assertTrue(await self._get("_sys_license_validated_at"))

    async def test_a_revoked_partner_key_is_dropped(self):
        """Unlike a duplicate, this is not something the partner can resolve at their end."""
        self._as_partner_token()

        await self._refresh({"valid": False, "reason": "revoked"})

        self.assertIsNone(await self._get("_sys_config_token"))

    async def test_going_over_the_cap_does_not_drop_the_key(self):
        """They fix it by shutting an installation down — which needs the key to still be here."""
        self._as_partner_token()

        await self._refresh({"valid": False, "reason": "over_cap"})

        self.assertEqual(await self._get("_sys_config_token"), "token.original")
        self.assertEqual(await self._get("_sys_license_duplicate_blocked"), "1")

    async def test_a_customer_token_still_takes_the_node_bound_path(self):
        self._as_partner_token(is_partner=False)

        fake = await self._refresh({"valid": True})

        self.assertIn("_nodeRef", fake.sent)
