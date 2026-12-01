# SPDX-License-Identifier: Apache-2.0
"""A user's time zone is always STORED, and follows their device until they choose one.

Server-side output (emails, PDFs, scheduled jobs) has no browser to ask, so "automatic"
cannot mean "store nothing". `User.timezone_auto` decides who updates the stored zone:
while it is on, the zone a signed-in browser reports (`ff_tz`) is adopted; choosing a zone
turns it off, and from then on the device never overrides it.

Also the fixture for ledger entry 39 (`keep_chosen_user_timezones`).

Run: ./fullfinity-server -c config.yaml test --module core -k test_user_timezone_auto
"""

import os

from starlette.requests import Request

from fullfinity.engine.base import get_model
from fullfinity.engine.locale_format import TZ_COOKIE
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import keep_chosen_user_timezones


def _request(cookies: dict) -> Request:
    header = "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()
    return Request({"type": "http", "method": "GET", "path": "/api/load_profile",
                    "headers": [(b"cookie", header)], "query_string": b""})


class UserTimezoneAutoBase(TestCase):
    async def _user(self, email, **vals):
        company = await get_model("Company").filter().first()
        return (await get_model("User").create(
            name="Zone Test", email=email, default_company=company, state="Activated", **vals
        ))[0]

    async def _reload(self, user):
        return await get_model("User").filter(id=user.id).first()


class TestCreateDefaults(UserTimezoneAutoBase):
    async def test_a_user_given_no_zone_follows_their_device(self):
        user = await self._user("tz_auto_none@example.com")
        self.assertEqual(user.timezone, "UTC")
        self.assertTrue(user.timezone_auto)

    async def test_a_zone_named_at_creation_is_a_choice(self):
        user = await self._user("tz_auto_named@example.com", timezone="Asia/Dubai")
        self.assertFalse(user.timezone_auto, "the first sign-in would replace a zone an admin picked")

    async def test_an_explicit_switch_stands(self):
        user = await self._user("tz_auto_explicit@example.com", timezone="Asia/Dubai", timezone_auto=True)
        self.assertTrue(user.timezone_auto)


class TestAdoptingTheDeviceZone(UserTimezoneAutoBase):
    async def test_device_zone_is_adopted_in_the_stored_spelling(self):
        user = await self._user("tz_adopt@example.com")
        self.assertTrue(await user.adopt_device_timezone("America/New_York"))
        user = await self._reload(user)
        self.assertEqual(user.timezone, "America/New York", "stored as the choice, not the IANA name")
        self.assertTrue(user.timezone_auto, "adopting must not switch automatic off")

    async def test_a_chosen_zone_is_never_overridden(self):
        user = await self._user("tz_chosen@example.com", timezone="Asia/Dubai")
        self.assertFalse(await user.adopt_device_timezone("Europe/London"))
        self.assertEqual((await self._reload(user)).timezone, "Asia/Dubai")

    async def test_unknown_or_hostile_zone_is_ignored(self):
        user = await self._user("tz_garbage@example.com")
        for zone in ("Mars/Olympus_Mons", "../../etc/passwd", "", "x" * 200):
            self.assertFalse(await user.adopt_device_timezone(zone), zone)
        self.assertEqual((await self._reload(user)).timezone, "UTC")

    async def test_same_zone_is_not_rewritten(self):
        user = await self._user("tz_same@example.com", timezone="Europe/London", timezone_auto=True)
        self.assertFalse(await user.adopt_device_timezone("Europe/London"))


class TestChoosingAZone(UserTimezoneAutoBase):
    async def test_changing_the_zone_switches_automatic_off(self):
        user = await self._user("tz_change@example.com")
        await user.update(timezone="Asia/Tokyo")
        self.assertFalse((await self._reload(user)).timezone_auto)

    async def test_resaving_the_same_zone_leaves_automatic_on(self):
        """A form re-submitting the unchanged value is not a choice."""
        user = await self._user("tz_resave@example.com")
        await user.update(timezone="UTC", name="Renamed")
        self.assertTrue((await self._reload(user)).timezone_auto)

    async def test_profile_save_with_a_new_zone_turns_automatic_off(self):
        """The Preferences switch may still read "on" when the person picks a zone — the
        pick wins, or the next sign-in silently undoes it."""
        user = await self._user("tz_profile@example.com")
        self.act_as(user)
        Profile = get_model("UserProfile")
        profile = Profile(**await Profile._default_get({}))
        self.assertTrue(profile.timezone_auto)
        profile.timezone = "Asia/Tokyo"  # the switch beside it still reads "on"
        await profile.action_save()
        user = await self._reload(user)
        self.assertEqual(user.timezone, "Asia/Tokyo")
        self.assertFalse(user.timezone_auto)


class TestLoadProfileAdoptsTheCookie(UserTimezoneAutoBase):
    async def test_app_boot_adopts_the_reported_zone(self):
        """The wiring, not just the method: `/api/load_profile` reads `ff_tz` and the response
        the reporting tab receives already carries the adopted zone."""
        from fullfinity.modules.core.routes.main import MainController

        admin = await self.ensure_admin_user()
        await admin.update(timezone="UTC", timezone_auto=True)
        self.act_as(admin)

        payload = await MainController().load_profile(_request({TZ_COOKIE: "Asia/Kolkata"}))

        self.assertEqual(payload["timezone"], "Asia/Kolkata")
        self.assertEqual((await self._reload(admin)).timezone, "Asia/Kolkata")


class TestMigrationKeepsChosenZones(UserTimezoneAutoBase):
    async def test_existing_non_utc_users_keep_their_zone(self):
        """Ledger entry 39. The column arrives True for everyone; anyone not on the UTC
        default had chosen their zone and must keep it."""
        chose = await self._user("tz_mig_chose@example.com", timezone="Asia/Dubai", timezone_auto=True)
        default = await self._user("tz_mig_default@example.com")

        await keep_chosen_user_timezones(type(self).env)

        self.assertFalse((await self._reload(chose)).timezone_auto)
        self.assertTrue((await self._reload(default)).timezone_auto)


class TestOneCookieName(TestCase):
    def test_every_writer_uses_the_cookie_the_server_reads(self):
        """Two browser runtimes write the device zone (the public islands framework and the
        app); the server reads `TZ_COOKIE`. A renamed cookie on either side fails nothing at
        runtime — the zone simply stops arriving — so the three are pinned together."""
        root = os.path.dirname(os.path.abspath(__file__))
        for _ in range(4):
            root = os.path.dirname(root)
        writers = (
            os.path.join(root, "fullfinity", "modules", "core", "static", "src", "js", "framework.js"),
            os.path.join(root, "app", "src", "utils", "reportTimeZone.js"),
        )
        for path in writers:
            with open(path) as fh:
                source = fh.read()
            self.assertIn(f'"{TZ_COOKIE}', source.replace("`", '"'), f"{path} no longer writes {TZ_COOKIE}")
