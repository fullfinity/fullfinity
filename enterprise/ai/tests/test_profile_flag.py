# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Whether this install offers AI rides `/api/load_profile`, and only where installed.

The client used to ask a route of its own, which meant every install WITHOUT this module
answered the question with a 404 — correct, but delivered through the browser's error
channel, so every user of every such install collected a console error at startup for a
question that had already been answered.

Both halves of the replacement fail silently, which is why they are pinned here:

  * An extension whose `__inherit__` does not resolve lands in a bucket composition never
    consumes. Nothing raises — the module imports, the class exists, its methods are
    callable — and the override simply never runs, so a licensed install with a key would
    show no AI anywhere and report nothing.
  * A database that never installed this module must not get the flag at all. The client
    reads a missing flag as false, which is the same answer the 404 carried.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k profile_flag
"""

from fullfinity.engine.controller import compose_controllers_for_db
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.ai.routes.profile import AiProfileController


def _composed_main(modules):
    """The `main` controller as it composes for a database with exactly `modules` installed.

    Keyed by a name no real database uses, so the per-database composition cache this
    populates cannot be mistaken for a live one.
    """
    return compose_controllers_for_db(
        f"_test_ai_profile_{'_'.join(sorted(modules))}", set(modules)
    ).get("main")


class TestTheFlagRidesTheProfile(TestCase):
    async def test_the_override_is_in_the_composed_profile_controller(self):
        """The seam that fails without raising: an extension composition never consumes."""
        composed = _composed_main({"core", "integrations", "ai"})
        self.assertIsNotNone(composed, "core declares the `main` base controller")
        self.assertIn(AiProfileController, composed.__mro__)

    async def test_the_override_wins_over_the_base(self):
        """In the MRO is not enough — it has to be the implementation that runs."""
        composed = _composed_main({"core", "integrations", "ai"})
        self.assertIs(composed.load_profile, AiProfileController.load_profile)

    async def test_an_install_without_the_module_never_sees_the_flag(self):
        """No extension, so no key — which the client reads as false, asking nothing."""
        composed = _composed_main({"core"})
        self.assertIsNotNone(composed)
        self.assertNotIn(AiProfileController, composed.__mro__)


class TestEveryUserCanBeAsked(TestCase):
    async def test_a_user_who_reads_no_integrations_gets_an_answer(self):
        """The profile every client loads asks `is_enabled()` for whoever is signed in. It
        read the AI integration AS them, and most staff may not read integrations: a
        cashier's or a salesperson's profile failed outright, so their app could not load
        its permissions. The browser journey (tests/journeys) found it as a cashier."""
        from fullfinity.enterprise.ai.services.client import is_enabled

        async with self.act_as_role("core_internal"):
            self.assertIn(await is_enabled(), (True, False))
