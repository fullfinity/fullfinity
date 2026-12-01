# SPDX-License-Identifier: Apache-2.0
"""The Events Overview counts the registrations made in the chosen period and compares them with
the period before."""
from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class EventOverviewPeriodTest(TestCase):
    async def _overview(self):
        return await get_model("EventOverview").new({}, True, ctx={"default_period": "Last 30 Days"})

    async def test_registrations_are_for_the_period(self):
        begin = utc_now() + timedelta(days=10)
        event = (await get_model("Event").create([{
            "name": "Period Conf", "state": "Published", "mode": "On-site",
            "date_begin": begin, "date_end": begin + timedelta(hours=6),
        }]))[0]
        contact = (await get_model("Contact").create(name="Period Attendee"))[0]
        before = await self._overview()

        Registration = get_model("Registration")
        await Registration.create([
            {"event": event.id, "attendee": contact.id, "state": "Confirmed", "registered_on": utc_now()},
            {"event": event.id, "attendee": contact.id, "state": "Draft",
             "registered_on": utc_now() - timedelta(days=40)},
        ])

        after = await self._overview()
        self.assertEqual(after.registrations, before.registrations + 1)
        self.assertEqual(after.confirmed_registrations, before.confirmed_registrations + 1)
        self.assertEqual(after.registrations_before, before.registrations_before + 1)
        self.assertEqual(after.confirmed_registrations_before, before.confirmed_registrations_before)

    async def test_changing_the_period_recomputes_the_figures(self):
        overview = await self._overview()
        overview.period = "Last 7 Days"
        await overview.on_period_change()
        self.assertIsNotNone(overview.checkin_rate_before)
