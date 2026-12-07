# SPDX-License-Identifier: Apache-2.0
"""A parameter a test set does not outlive the test.

`get_param` memoises on the env, and the test harness keeps one env for the whole run while it
rolls each test back. A value a test set and read stayed in the memo after the rollback, so the
NEXT test read it: a payouts test's `base_url = https://moved.example` reached core's email tests,
but only in a run that held both modules — so CI, which runs them apart, stayed green.

The two tests run in name order: the first sets and reads a value, the second must not see it.

Run: ./fullfinity-server -c config.yaml test --module core -k param_memo
"""

from fullfinity.engine.middleware import get_param, set_param
from fullfinity.engine.testing import TestCase

_NAME = "test_param_memo_probe"


class ParamMemoRolledBackTest(TestCase):
    async def test_1_a_test_sets_and_reads_a_param(self):
        await set_param(_NAME, "set by the first test")
        self.assertEqual(await get_param(_NAME), "set by the first test")

    async def test_2_the_next_test_does_not_see_it(self):
        self.assertIsNone(await get_param(_NAME))
