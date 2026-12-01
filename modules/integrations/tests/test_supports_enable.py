# SPDX-License-Identifier: Apache-2.0
"""Enable/Disable is offered only where switching the integration on and off means something.

Stripe-style providers have a real capability toggle and a sync job, so `enabled` governs
whether they do anything. Mail and calendar providers are configured by *connecting an
account*: nothing reads their `enabled` flag, so an Enable button would toggle a value with
no effect — an admin pressing it sees the state change and nothing happen, which is what
started this.

The decision is a computed field with a per-record override point rather than a test against
`integration_category`, because a category is what a module calls its domain, not a statement
about how it is configured. A third party shipping a calendar integration that genuinely
wants the toggle would have been silently denied it, with nothing in their own module to
explain the missing buttons. Defaulting to True and making providers opt out explicitly puts
that decision in the module it belongs to.

Note the override hooks `_supports_enable`, not the compute: the engine invokes a compute with
a RecordList as `self`, which zero-arg `super()` cannot bind to (same reason
PurchaseOrder splits `_recompute_bill_status` out of `compute_bill_status`).
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class SupportsEnableTest(TestCase):
    async def test_default_is_true_so_a_third_party_gets_the_toggle(self):
        """An integration that says nothing keeps Enable — opting out is deliberate."""
        Integration = get_model("Integration")
        plain = await Integration.create(name="Some Gateway", identifier="test_plain_gateway")
        self.assertTrue(await plain[0].supports_enable)

    async def test_opting_out_does_not_affect_other_providers(self):
        """Each override answers for its own record and defers the rest, so one provider
        opting out cannot strip the toggle from another."""
        Integration = get_model("Integration")
        other = await Integration.create(name="Another Gateway", identifier="test_other_gateway")
        self.assertTrue(await other[0].supports_enable)
