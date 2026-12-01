# SPDX-License-Identifier: Apache-2.0
"""The licence block — what an install does once Enterprise has lapsed past its grace.

THE POLICY, and why each half is pinned here:

An expired licence is not a degraded mode. For 14 days nothing changes and a banner counts down;
after that the backoffice refuses, and the only two moves are Renew and Downgrade to Free. What it
replaced was worse than either: enterprise code embedded in free paths raised piecemeal wherever
it happened to sit, so the product broke somewhere different for every customer and none of the
breakages named their cause (a subscriptions aggregate on SaleOrder took down an entire storefront
this way — every cart create raised, so no cart ever persisted).

Three properties make that defensible rather than merely strict, and all three fail SILENTLY:

  * **The door still opens.** Sign in, load the shell, read the state, activate or downgrade. Drop
    one of those paths from the exempt list and the blocker becomes a wall with no door — the
    customer can neither renew nor leave.
  * **Only the licensee is stopped.** Their staff owe the money and have the buttons. Their
    customers — portal contacts, shoppers, anonymous visitors — have neither, and blocking them
    punishes third parties to send a message to someone else.
  * **The install can still recover by itself.** The daily entitlement refresh is how a renewal
    reaches the instance. Stop it with everything else and paying again changes nothing until
    somebody re-activates by hand.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k license_block
"""

import os

import yaml

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine import middleware, scheduler


class TestTheDoorStaysOpen(TestCase):
    def test_recovery_paths_are_exempt(self):
        """Every step of renew-or-downgrade, start to finish. Each entry is load-bearing:
        without `load_profile` the client never learns it is blocked and shows an empty app;
        without `activate` a bought renewal cannot be entered; without `downgrade_to_free` the
        customer who chose not to renew is locked out of their own free modules and data."""
        for path in (
            "/api/load_profile",
            "/api/config/activate",
            "/api/config/downgrade_to_free",
        ):
            self.assertTrue(
                any(path.startswith(p) for p in middleware._LICENSE_BLOCK_EXEMPT_PREFIXES),
                msg=f"{path} must stay reachable while blocked, or the blocker has no door",
            )

    def test_the_exemption_is_a_prefix_match_not_a_whole_path(self):
        """Several of these carry a trailing segment (a token, a database name), so an equality
        test would exempt the bare path and block the real request."""
        self.assertTrue(
            any("/api/config/activate/sometoken".startswith(p)
                for p in middleware._LICENSE_BLOCK_EXEMPT_PREFIXES)
        )

    async def test_ordinary_backoffice_paths_are_not_exempt(self):
        """The list is a door, not a hole. If a broad prefix crept in — `/api`, say — the block
        would stop applying to the thing it exists to stop."""
        for path in ("/api/execute/AutomationRule/add_step", "/api/ai/ask", "/api/query/SaleOrder"):
            self.assertFalse(
                any(path.startswith(p) for p in middleware._LICENSE_BLOCK_EXEMPT_PREFIXES),
                msg=f"{path} must be blocked on a lapsed install",
            )


class TestOnlyTheLicenseeIsStopped(TestCase):
    async def test_a_portal_caller_is_never_refused(self):
        """A portal contact holds no `core_internal`, so the check returns before it ever asks
        about the licence. Pinned because the alternative — refusing them — is the decision this
        design most deliberately did NOT take: they have no licence to renew and no button to
        press, and their pages are the customer's business, not ours to switch off."""
        # Reaching the licence question at all would need an env; returning early is the point.
        await middleware._refuse_when_license_blocked(
            _FakeRequest("/api/query/SaleOrder"), ["core_portal"]
        )

    async def test_an_anonymous_caller_is_never_refused(self):
        await middleware._refuse_when_license_blocked(_FakeRequest("/shop/api/cart"), [])


class TestTheInstallCanRecover(TestCase):
    def test_the_entitlement_refresh_keeps_running(self):
        """The one job exempt from the background stop — and the reason the block is escapable
        without human intervention."""
        self.assertIn(("Module", "refresh_license"), scheduler._LICENSE_BLOCK_EXEMPT_CRONS)

    def test_the_exemption_still_matches_the_shipped_cron(self):
        """The exemption is keyed on (model, method) because CronJob has no `identifier` field —
        the seed's `identifier:` is the data loader's cross-reference key and never reaches the
        row. That makes a rename of either half silently stop matching, so it is checked against
        the seed rather than assumed."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
        seed = os.path.join(
            root, "fullfinity", "modules", "core", "data", "license_refresh_cron.yaml"
        )
        with open(seed, encoding="utf-8") as fh:
            records = yaml.safe_load(fh)
        record = next(r for r in records if r.get("data_type") == "CronJob")
        self.assertIn(
            (record["model"], record["method"]),
            scheduler._LICENSE_BLOCK_EXEMPT_CRONS,
            msg="the licence-refresh cron was renamed and the exemption no longer matches it",
        )

    def test_nothing_else_is_exempt(self):
        """Every other job stops. A lapsed instance that kept posting entries and renewing
        subscriptions overnight, while its operators could not open the app to see any of it,
        would be a worse state than either of the two the policy offers."""
        self.assertEqual(len(scheduler._LICENSE_BLOCK_EXEMPT_CRONS), 1)


class _FakeRequest:
    """Just the URL path — the only thing the check reads before deciding the caller is external."""

    def __init__(self, path):
        self.url = type("_U", (), {"path": path})()



class TestInstallationLicenceLapsed(TestCase):
    """What the command-line update asks before it starts: has THIS installation's licence lapsed,
    with Enterprise apps installed? Not the request door's per-caller answer — a command-line
    process holds no staff session and is never refused there, which is why the update used to
    run straight into a LicenseError halfway through."""

    async def _lapsed(self, installed, bypass):
        from unittest import mock

        from fullfinity.engine.api.licensing import installation_licence_lapsed
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.licensing import check

        Params = get_model("Params")
        for name in ("_sys_config_token", "_sys_license_validated_at"):
            row = await Params.filter(name=name).first()
            if row:
                await row.delete()
        check.set_test_license_bypass(bypass)
        self.addCleanup(lambda: check.set_test_license_bypass(True))
        await check._invalidate_config_cache()
        self.addCleanup(check._invalidate_config_cache)
        with mock.patch.object(check, "get_config", lambda key, default=None: default):
            return await installation_licence_lapsed(env_ctx.get(), installed)

    async def test_an_unlicensed_install_with_enterprise_apps_has_lapsed(self):
        self.assertTrue(await self._lapsed({"core", "accounting"}, bypass=False))

    async def test_a_free_install_never_lapses(self):
        self.assertFalse(await self._lapsed({"core", "sales"}, bypass=False))

    async def test_a_licensed_install_has_not_lapsed(self):
        self.assertFalse(await self._lapsed({"core", "accounting"}, bypass=True))
