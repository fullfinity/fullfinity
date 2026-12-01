# SPDX-License-Identifier: Apache-2.0
"""Cross-origin calls are allowed, but never with the visitor's cookies by default.

The API reflected every origin WITH credentials. SameSite=Lax cookies travel between same-site
subdomains, so a page on any sibling subdomain — every SaaS tenant is one — could read another
tenant's API as the signed-in user. Credentials are now off unless a deployment names the origins
that may carry them; uncredentialed calls (the live-chat widget on a customer's site) still work.

Run: ./fullfinity-server -c config.yaml test --module core -k cors_no_credentials
"""
from fullfinity.engine import config
from fullfinity.engine.config import cors_options
from fullfinity.engine.exceptions import ConfigurationError
from fullfinity.engine.testing import TestCase


class TestCorsCarriesNoCredentials(TestCase):
    def _cors(self):
        return cors_options()

    def _set(self, key, value):
        had, previous = key in config.GLOBAL_CONFIG, config.GLOBAL_CONFIG.get(key)
        config.GLOBAL_CONFIG[key] = value
        self.addCleanup(lambda: config.GLOBAL_CONFIG.__setitem__(key, previous) if had
                        else config.GLOBAL_CONFIG.pop(key, None))

    async def test_credentials_are_off_by_default(self):
        self.assertFalse(self._cors()["allow_credentials"])

    async def test_any_origin_may_still_call_without_credentials(self):
        """The live-chat widget is a cookieless cross-origin embed."""
        self.assertEqual(self._cors()["allow_origin_regex"], r".*")

    async def test_credentials_go_only_to_the_origins_named(self):
        self._set("CORS_ALLOW_CREDENTIALS", True)
        self._set("CORS_ORIGIN_REGEX", r"https://app\\.example\\.com")
        options = self._cors()
        self.assertTrue(options["allow_credentials"])
        self.assertEqual(options["allow_origin_regex"], r"https://app\\.example\\.com")

    async def test_credentials_for_any_origin_are_refused(self):
        self._set("CORS_ALLOW_CREDENTIALS", True)
        self._set("CORS_ORIGIN_REGEX", None)
        with self.assertRaises(ConfigurationError):
            self._cors()
