# SPDX-License-Identifier: Apache-2.0
"""`DB_SSL` accepts the boolean spellings a deployment writes, not only asyncpg's sslmode names.

It is read with a `None` default (the "not configured" state is meaningful — it lets the loopback
rule decide), so nothing coerces the string that an environment variable always is. asyncpg reads
a string as an sslmode NAME, so `DB_SSL=false` reached it as one and raised on the first request
that opened a pool — long after the container had started and reported healthy.
"""
from fullfinity.engine.db import _parse_ssl_setting
from fullfinity.engine.testing import TestCase


class TestDbSslSetting(TestCase):
    async def test_boolean_spellings_become_booleans(self):
        for raw in ("false", "False", "  FALSE ", "0", "no", "off"):
            self.assertIs(_parse_ssl_setting(raw), False, raw)
        for raw in ("true", "True", "1", "yes", "on"):
            self.assertIs(_parse_ssl_setting(raw), True, raw)

    async def test_sslmode_names_pass_through(self):
        # asyncpg's own vocabulary has to survive untouched, or a deployment that correctly
        # asked for verify-full would silently get something else.
        for mode in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full"):
            self.assertEqual(_parse_ssl_setting(mode), mode)

    async def test_unset_stays_unset(self):
        # None is the third state: it lets the loopback rule turn SSL off for a local host and
        # leaves asyncpg's default negotiation alone for a remote one.
        self.assertIsNone(_parse_ssl_setting(None))

    async def test_non_string_values_untouched(self):
        # A deployment may pass a real SSLContext programmatically; it is not a string and must
        # not be interpreted as one.
        sentinel = object()
        self.assertIs(_parse_ssl_setting(sentinel), sentinel)
        self.assertIs(_parse_ssl_setting(True), True)
        self.assertIs(_parse_ssl_setting(False), False)
