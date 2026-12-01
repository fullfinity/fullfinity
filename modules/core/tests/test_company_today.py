# SPDX-License-Identifier: Apache-2.0
"""What day it is, for a company: company_today / company_now.

`date.today()` is the server's clock (UTC on a Cloud node) and the UTC date is no better: an
invoice raised on a New York evening was dated tomorrow, one raised before dawn in Dubai or Mumbai
yesterday — at a month's end, in the wrong tax period. A company now has a time zone, and its day
is read on it.

Run: ./fullfinity-server -c config.yaml test --module core -k test_company_today
"""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from fullfinity.engine.base import company_date, company_day_start, company_today, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.core.migrations import give_companies_their_timezone

# 25 hours apart: whatever the hour, these two are on different calendar days.
AHEAD, BEHIND = "Pacific/Kiritimati", "Pacific/Pago Pago"


class TestCompanyToday(TestCase):
    async def _company(self, zone, **vals):
        return (await get_model("Company").create(name=f"TZ {zone}", timezone=zone, **vals))[0]

    async def test_today_is_the_companys_own_day(self):
        ahead, behind = await self._company(AHEAD), await self._company(BEHIND)
        self.assertEqual(await company_today(ahead), datetime.now(ZoneInfo(AHEAD)).date())
        self.assertEqual(await company_today(behind.id), datetime.now(ZoneInfo("Pacific/Pago_Pago")).date())
        self.assertNotEqual(await company_today(ahead), await company_today(behind))

    async def test_a_day_begins_at_the_companys_midnight(self):
        # New York in January is UTC-5: its 15 January begins at 05:00 UTC, not 00:00.
        company = await self._company("America/New York")
        start = await company_day_start(date(2026, 1, 15), company)
        self.assertEqual(start, datetime(2026, 1, 15, 5, 0, tzinfo=timezone.utc))
        # In July (UTC-4, daylight time) at 04:00.
        self.assertEqual(await company_day_start(date(2026, 7, 15), company.id),
                         datetime(2026, 7, 15, 4, 0, tzinfo=timezone.utc))
        # Today by default.
        self.assertEqual((await company_day_start(company=company)).astimezone(ZoneInfo("America/New_York")).date(),
                         await company_today(company))

    async def test_an_instant_falls_on_the_companys_date(self):
        company = await self._company("America/New York")
        evening = datetime(2026, 1, 15, 2, 30)          # naive UTC: 21:30 on the 14th in New York
        self.assertEqual(await company_date(evening, company), date(2026, 1, 14))
        self.assertEqual(await company_date(evening.replace(tzinfo=timezone.utc), company.id), date(2026, 1, 14))
        self.assertEqual(await company_date(evening, await self._company("Asia/Dubai")), date(2026, 1, 15))

    async def test_a_changed_zone_is_read_at_once(self):
        company = await self._company(AHEAD)
        first = await company_today(company)
        await company.update(timezone=BEHIND)
        self.assertNotEqual(await company_today(company), first, "the cached zone was not dropped")

    async def test_a_new_company_takes_its_creators_zone(self):
        admin = await self.role_user("core_admin")
        await admin.update(timezone="Asia/Dubai", timezone_auto=False)
        async with self.act_as_role("core_admin"):
            company = (await get_model("Company").create(name="Made in Dubai"))[0]
        self.assertEqual(company.timezone, "Asia/Dubai")

    async def test_existing_companies_take_their_users_zone(self):
        Company, User = get_model("Company"), get_model("User")
        # Raw rows, as an upgrade finds them: the column is new and blank.
        unset = (await Company.create(name="Unset Co"))[0]
        alone = (await Company.create(name="No Users Co"))[0]
        chosen = (await Company.create(name="Chosen Co", timezone="Asia/Dubai"))[0]
        await Company.filter(id__in=[unset.id, alone.id]).update(timezone=None)
        for i, zone in enumerate(["America/New York", "America/New York", "Europe/London"]):
            await User.create(name=f"u{i}", email=f"tz-u{i}@example.test", timezone=zone,
                              default_company=unset.id, allowed_companies=[["link", [unset.id]]])

        await give_companies_their_timezone(self.env)
        await give_companies_their_timezone(self.env)   # a replay changes nothing

        zones = {c.id: c.timezone for c in await Company.filter(id__in=[unset.id, alone.id, chosen.id]).all()}
        self.assertEqual(zones, {unset.id: "America/New York", alone.id: "UTC", chosen.id: "Asia/Dubai"})
