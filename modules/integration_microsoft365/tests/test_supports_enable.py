# SPDX-License-Identifier: Apache-2.0
"""This provider is configured by connecting an account, so it carries no Enable toggle.

Asserted here rather than in `integrations` because the opt-out only exists when this module
is installed — in the base module's own test run it would skip and prove nothing. See
`integrations/tests/test_supports_enable.py` for the mechanism and why it is a per-record
override rather than a category test.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class Microsoft365SupportsEnableTest(TestCase):
    async def test_provider_offers_no_enable_toggle(self):
        record = await get_model("Integration").filter(identifier="integration_microsoft365").with_fields("id", "supports_enable").get()
        self.assertFalse(
            record.supports_enable,
            "nothing reads `enabled` for this provider, so Enable would toggle a dead value",
        )

    async def test_other_integrations_keep_theirs(self):
        """Opting out answers for this record only — it must not strip the toggle elsewhere."""
        other = await get_model("Integration").create(name="Gateway", identifier="test_gw_microsoft365")
        self.assertTrue(await other[0].supports_enable)
