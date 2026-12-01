# SPDX-License-Identifier: Apache-2.0
"""A customer activates their installation with the activation code from their account portal.

The portal hands a buyer an ACTIVATION CODE; a licence KEY only exists once the licence is bound
to an installation, which needs that installation's node ref. The installation's activate
endpoint accepted a key only, so a customer who had just bought a licence had nothing they could
enter — their code was refused as an invalid key. One field now takes either: a code is exchanged
with the licence server (which binds the licence here and returns its key), a key is validated as
before.

Run: ./fullfinity-server -c config.yaml test --module core -k license_activation_code
"""
from unittest import mock

from fastapi import HTTPException

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Request:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _Hub:
    """The licence server, as httpx.AsyncClient sees it."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None):
        self.calls.append((url, json))
        path = url.split("fullfinity.com", 1)[-1]
        return _Response(self.answers[path])


class TestActivationCode(TestCase):
    async def setUp(self):
        await super().setUp()
        Params = get_model("Params")
        if not await Params.filter(name="_sys_node_ref").first():
            await Params.create(name="_sys_node_ref", value="node-under-test")
        self.node_ref = (await Params.filter(name="_sys_node_ref").first()).value

    async def _activate(self, entered, answers):
        from fullfinity.engine.api.licensing import activate_config

        hub = _Hub(answers)
        Module = get_model("Module")

        async def nothing(*a, **k):
            return None

        with mock.patch("httpx.AsyncClient", hub), \
                mock.patch.object(Module, "install_implicit_modules", nothing), \
                mock.patch("fullfinity.engine.licensing.check._invalidate_config_cache", nothing):
            result = await activate_config(_Request({"_configToken": entered}))
        return hub, result

    async def _stored(self):
        row = await get_model("Params").filter(name="_sys_config_token").first()
        return row.value if row else None

    async def test_the_portal_code_activates_this_installation(self):
        hub, result = await self._activate("Xy3_kQ-portalCode-24chars", {
            "/api/licensing/activate": {"success": True, "_configToken": "payload.signature"},
        })
        self.assertTrue(result["success"])
        [(url, sent)] = hub.calls
        self.assertTrue(url.endswith("/api/licensing/activate"))
        self.assertEqual(sent["activation_code"], "Xy3_kQ-portalCode-24chars")
        self.assertEqual(sent["_nodeRef"], self.node_ref, "the licence must bind to THIS installation")
        self.assertTrue(sent["_configSeed"])
        self.assertEqual(await self._stored(), "payload.signature")

    async def test_a_key_is_still_validated_as_before(self):
        hub, result = await self._activate("signed.license.key", {
            "/api/licensing/validate": {"valid": True},
        })
        self.assertTrue(result["success"])
        [(url, sent)] = hub.calls
        self.assertTrue(url.endswith("/api/licensing/validate"))
        self.assertEqual(sent["_configToken"], "signed.license.key")

    async def test_a_code_the_server_refuses_says_why(self):
        with self.assertRaises(HTTPException) as caught:
            await self._activate("NotARealCode", {
                "/api/licensing/activate": {"success": False,
                                            "error": "This license is already activated on another installation"},
            })
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("another installation", caught.exception.detail)

    async def test_a_code_on_a_blocked_installation_moves_the_licence_here(self):
        """Blocked as a duplicate, the shell shows the blocker, whose one field takes the code.
        Activating re-bound the node ref the copies share and stayed blocked; the code now moves
        the licence here (takeover), which is what clears the other installation's claim."""
        Module = get_model("Module")
        await Module._set_license_param("_sys_license_duplicate_blocked", "1")
        await Module._set_license_param("_sys_license_validated_at", "1")
        hub, result = await self._activate("Xy3_kQ-portalCode-24chars", {
            "/api/licensing/takeover": {"success": True, "_configToken": "moved.here"},
        })
        self.assertTrue(result["success"])
        [(url, _sent)] = hub.calls
        self.assertTrue(url.endswith("/api/licensing/takeover"))
        params = get_model("Params")
        self.assertIsNone(await params.filter(name="_sys_license_duplicate_blocked").first())
        stamp = await params.filter(name="_sys_license_validated_at").first()
        self.assertGreater(int(stamp.value), 1, "activation is successful contact: the clock restarts")
        self.assertEqual(await self._stored(), "moved.here")


class TestPartnerKeyActivation(TestActivationCode):
    """A partner key is checked in with the licence server before it is kept.

    It used to be stored on the strength of its signature alone. A revoked or over-cap key was
    accepted, and an installation that never reached the server never started the no-contact
    clock — so a partner key pasted onto an installation with fullfinity.com blocked worked there
    forever, uncounted and unrevocable. Every other way a licence arrives already asks the server.

    The verifier is stubbed: a genuine partner token must be signed by the key compiled into the
    engine, which the suite has no access to. What is under test is the exchange, not the signature.
    """

    async def setUp(self):
        await super().setUp()
        from fullfinity.engine.licensing import check

        original = check._verify_partner_token
        check._verify_partner_token = lambda token, check_expiry=True, **kw: (
            {"partner": "ref-1", "e": 99999999999, "i": 2} if token.startswith("partner.") else None
        )
        self.addCleanup(lambda: setattr(check, "_verify_partner_token", original))

    async def test_a_partner_key_checks_in_before_it_is_kept(self):
        hub, result = await self._activate("partner.key", {
            "/api/licensing/validate_partner": {"valid": True, "_configToken": "partner.key"},
        })
        self.assertTrue(result["success"])
        [(url, sent)] = hub.calls
        self.assertTrue(url.endswith("/api/licensing/validate_partner"))
        self.assertEqual(sent["_configToken"], "partner.key")
        self.assertIn("_instanceId", sent, "the server counts installations against the cap")
        self.assertEqual(await self._stored(), "partner.key")
        stamp = await get_model("Params").filter(name="_sys_license_validated_at").first()
        self.assertTrue(stamp and stamp.value, "a successful check-in starts the no-contact clock")

    async def test_a_renewed_key_from_the_server_is_what_is_stored(self):
        await self._activate("partner.key", {
            "/api/licensing/validate_partner": {"valid": True, "_configToken": "partner.renewed"},
        })
        self.assertEqual(await self._stored(), "partner.renewed")

    async def test_a_key_the_server_refuses_is_not_kept(self):
        for answer in (
            {"valid": False, "reason": "revoked", "error": "This partner key is no longer valid"},
            {"valid": False, "reason": "over_cap",
             "error": "This partner key is in use on more installations than the license allows"},
        ):
            with self.assertRaises(HTTPException) as caught:
                await self._activate("partner.key", {"/api/licensing/validate_partner": answer})
            self.assertEqual(caught.exception.status_code, 400)
            self.assertEqual(caught.exception.detail, answer["error"])
            self.assertNotEqual(await self._stored(), "partner.key", answer["reason"])


class TestPartnerKeyNeedsContact(TestCase):
    """A stored partner key counts only once the licence server has accepted this installation.

    A customer token that has never reached the server is left alone, because activating one
    always asks the server first. A partner key with no successful check-in was never accepted by
    anyone, so it is out of contact — not licensed for ever."""

    async def setUp(self):
        await super().setUp()
        from fullfinity.engine.licensing import check

        self.check = check
        Params = get_model("Params")
        row = await Params.filter(name="_sys_config_token").first()
        if row:
            await row.update(value="partner.key")
        else:
            await Params.create(name="_sys_config_token", value="partner.key")
        stale = await Params.filter(name="_sys_license_validated_at").first()
        if stale:
            await stale.delete()

        original = check._verify_partner_token
        check._verify_partner_token = lambda token, check_expiry=True, **kw: (
            {"partner": "ref-1", "e": 99999999999, "i": 2} if token.startswith("partner.") else None
        )
        self.addCleanup(lambda: setattr(check, "_verify_partner_token", original))
        check.set_test_license_bypass(False)
        self.addCleanup(lambda: check.set_test_license_bypass(True))
        await check._invalidate_config_cache()
        self.addCleanup(check._invalidate_config_cache)

    async def _state(self):
        from fullfinity.engine.context import env_ctx

        await self.check._invalidate_config_cache()
        with mock.patch.object(self.check, "get_config", lambda key, default=None: default):
            return await self.check._get_config_state(env_ctx.get())

    async def test_a_partner_key_that_never_checked_in_is_out_of_contact(self):
        state = await self._state()
        self.assertFalse(state["_cacheReady"])
        self.assertTrue(state["_offlineLapsed"])

    async def test_a_recent_check_in_licenses_it(self):
        import time

        await get_model("Module")._set_license_param("_sys_license_validated_at", str(int(time.time())))
        state = await self._state()
        self.assertTrue(state["_cacheReady"])
        self.assertFalse(state.get("_offlineLapsed", False))
