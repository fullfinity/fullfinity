# SPDX-License-Identifier: Apache-2.0
"""Tests for the endpoint-resolution seam shared by every integration category.

A vendor's sandbox is usually gated behind already being their customer, so a provider has
to be developable against a stub. The one rule: a live integration can never be redirected.

`supports_test_mode` is covered here at its base value only (False — a category interface
opts in); the per-category opt-in is asserted in each category's own tests, where the
interface that declares it is installed.

Run with:
    ./fullfinity-server -c config.yaml test --module integrations
"""

from fullfinity.engine.base import get_model, ValidationError
from fullfinity.engine.testing import TestCase

TEST_HOST = "https://sandbox.vendor.example"
LIVE_HOST = "https://api.vendor.example"


class TestSandboxOverride(TestCase):
    async def _integration(self, name, **vals):
        Integration = get_model("Integration")
        integ = await Integration.create(name=name, **vals)
        return await Integration.filter(id=integ.id).prefetch_related("module").first()

    async def test_a_test_integration_calls_the_override(self):
        integ = await self._integration(
            "Sandbox Provider", integration_mode="Test", sandbox_url="http://localhost:8787"
        )
        self.assertEqual(await integ.api_base_url(TEST_HOST, LIVE_HOST), "http://localhost:8787")

    async def test_a_trailing_slash_does_not_double_up(self):
        integ = await self._integration(
            "Slash Provider", integration_mode="Test", sandbox_url="http://localhost:8787/"
        )
        self.assertEqual(await integ.api_base_url(TEST_HOST, LIVE_HOST), "http://localhost:8787")

    async def test_without_an_override_the_vendors_own_sandbox_is_used(self):
        integ = await self._integration("Plain Provider", integration_mode="Test")
        self.assertEqual(await integ.api_base_url(TEST_HOST, LIVE_HOST), TEST_HOST)

    async def test_live_always_calls_the_vendor(self):
        """Belt to the validation's braces: even holding a stored override, a live
        integration resolves to the vendor's own host."""
        integ = await self._integration(
            "Live Provider", integration_mode="Test", sandbox_url="http://localhost:8787"
        )
        integ.integration_mode = "Live"
        self.assertEqual(await integ.api_base_url(TEST_HOST, LIVE_HOST), LIVE_HOST)

    async def test_a_single_host_vendor_still_honours_the_override(self):
        """A vendor whose key (not host) picks the network passes the same URL twice — the
        reason every provider routes through here rather than returning its constant."""
        integ = await self._integration(
            "One Host Provider", integration_mode="Test", sandbox_url="http://localhost:8787"
        )
        self.assertEqual(await integ.api_base_url(LIVE_HOST, LIVE_HOST), "http://localhost:8787")

    async def test_going_live_with_an_override_is_refused(self):
        """Refused at the write, not ignored at the call — transacting for real against a
        stub is the one outcome this must not allow."""
        integ = await self._integration(
            "Switching Provider", integration_mode="Test", sandbox_url="http://localhost:8787"
        )
        with self.assertRaises(ValidationError):
            await integ.update(integration_mode="Live")

    async def test_a_nonsense_url_is_refused(self):
        integ = await self._integration("Typo Provider", integration_mode="Test")
        with self.assertRaises(ValidationError):
            await integ.update(sandbox_url="localhost:8787")


class TestSupportsTestModeDefault(TestCase):
    async def test_an_integration_with_no_category_interface_has_no_test_mode(self):
        """False by default, so a provider with no test environment shows neither control
        instead of a Test/Live switch that changes no endpoint."""
        Integration = get_model("Integration")
        integ = await Integration.create(name="Bare Provider", integration_category="Communication")
        integ = await Integration.filter(id=integ.id).first()
        self.assertFalse(integ.supports_test_mode)


class TestLiveIntegrationInACopy(TestCase):
    """A copy of the database (a staging copy, a restored dump) must not reach a vendor with the
    live installation's credentials — reads included, since a read still rotates single-use tokens
    and spends production's quota. Test mode keeps working, so a copy can still exercise a flow."""

    async def _integration(self, mode):
        Integration = get_model("Integration")
        integ = await Integration.create(name=f"Copy {mode} Provider")
        integ = await Integration.filter(id=integ.id).first()
        integ.integration_mode = mode
        return integ

    async def _as_copy(self):
        from fullfinity.engine import environment

        await environment._write_param(type(self).env.conn, "7000000000000000000:0")

    async def test_live_is_refused_in_a_copy(self):
        from fullfinity.engine.exceptions import UserError

        integ = await self._integration("Live")
        await self._as_copy()
        with self.assertRaises(UserError):
            await integ.api_base_url(TEST_HOST, LIVE_HOST)

    async def test_test_mode_still_works_in_a_copy(self):
        integ = await self._integration("Test")
        await self._as_copy()
        self.assertEqual(await integ.api_base_url(TEST_HOST, LIVE_HOST), TEST_HOST)

    async def test_live_works_in_the_live_database(self):
        from fullfinity.engine import environment

        await environment.mark_live(type(self).env.conn)
        integ = await self._integration("Live")
        self.assertEqual(await integ.api_base_url(TEST_HOST, LIVE_HOST), LIVE_HOST)
