"""Guard: the data-access license gate must resist a one-line monkeypatch of the public check.

The documented easy attack against a self-hosted install is to rebind the license verifier, e.g.
`licensing.check._validate_config = lambda *_: True`, which would re-enable every enterprise
enforcement site at once. The authoritative gate used by the data layer (`_enterprise_licensed`)
is hardened against exactly that: it computes from a genuine reference captured at import AND trips
when a public gate symbol has been rebound, so the "unlock" instead BLOCKS enterprise data access.

This is bar-raising, not foolproofing (a determined attacker can still binary-patch the compiled
.so) — but it ensures the trivial, no-skill monkeypatch no longer works against the data gate.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.licensing import check


class TestLicenseTamperResistance(TestCase):
    async def test_monkeypatched_validate_config_does_not_unlock_data_gate(self):
        orig_bypass = check._TEST_LICENSE_BYPASS
        orig_validate = check._validate_config
        orig_state = check._get_config_state
        import fullfinity.engine.licensing as pkg

        # Simulate a self-hosted attacker: bypass OFF (as at serve time), then swap the public
        # verifiers in BOTH the module and the package namespace callers import from.
        check.set_test_license_bypass(False)
        try:

            async def _always_true(_env):
                return True

            async def _always_ready(_env):
                return {"_cacheReady": True}

            check._validate_config = _always_true
            check._get_config_state = _always_ready
            pkg._validate_config = _always_true
            pkg._get_config_state = _always_ready

            # The patched public gate now lies...
            self.assertTrue(await check._validate_config(None))
            # ...but the authoritative gate detects the swap and denies enterprise access.
            self.assertFalse(
                await check._enterprise_licensed(None),
                "monkeypatching _validate_config must NOT re-enable the enterprise data gate",
            )
        finally:
            check._validate_config = orig_validate
            check._get_config_state = orig_state
            pkg._validate_config = orig_validate
            pkg._get_config_state = orig_state
            check.set_test_license_bypass(orig_bypass)

    async def test_authoritative_gate_allows_under_normal_bypass(self):
        # Sanity: with the genuine symbols intact and the in-process test bypass ON, the
        # authoritative gate permits access exactly like the public one (no divergence / lockout).
        orig_bypass = check._TEST_LICENSE_BYPASS
        check.set_test_license_bypass(True)
        try:
            self.assertTrue(await check._enterprise_licensed(None))
        finally:
            check.set_test_license_bypass(orig_bypass)
