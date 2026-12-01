# SPDX-License-Identifier: Apache-2.0
"""A setting one test writes is gone for the next test.

Global settings are read through an in-process Params cache that is invalidated after a
commit, and a test never commits — its savepoint removes the row, but the cached value
survived. So a test that turned `allow_signup` on made a later test see signup enabled
"out of the box", and only when the later test happened to run after it: file order is
filesystem order, so the suite passed on one machine and failed in CI.

The two methods run in name order (the runner sorts them), so `test_1` writes and
`test_2` reads after the savepoint has rolled `test_1` back.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ParamCacheIsolationTest(TestCase):
    async def test_1_a_test_turns_a_global_setting_on(self):
        Params = get_model("Params")
        Configuration = get_model("Configuration")
        existing = await Params.filter(name="allow_signup").first()
        if existing:
            await existing.update(value="True")
        else:
            await Params.create(name="allow_signup", value="True")
        self.assertTrue(
            await Configuration.get_config("allow_signup"),
            "precondition: the write is visible inside the test that made it",
        )

    async def test_2_the_next_test_sees_the_shipped_default(self):
        Configuration = get_model("Configuration")
        self.assertFalse(
            await Configuration.get_config("allow_signup"),
            "the previous test's setting outlived its rollback",
        )
