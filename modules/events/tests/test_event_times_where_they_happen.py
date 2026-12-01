# SPDX-License-Identifier: Apache-2.0
"""An event's times are shown where it happens — and an online event's in the reader's clock.

A 9:00 keynote in Sydney starts at 9:00 Sydney time whoever is reading; showing it in UTC
(as the public pages did) put it on the previous day. An online event has no room, so the
reader's own time is the useful one.

Run: ./fullfinity-server -c config.yaml test --module events -k test_event_times_where_they_happen
"""

from datetime import datetime

from fullfinity.engine.base import get_model
from fullfinity.engine.locale_format import format_datetime, resolve_timezone
from fullfinity.engine.testing import TestCase

# 22:00 UTC on 10 Nov = 09:00 on 11 Nov in Sydney (AEDT, UTC+11).
BEGIN = datetime(2026, 11, 10, 22, 0)


class TestEventTimes(TestCase):
    async def _event(self, mode="On-site", tz="Australia/Sydney"):
        return (await get_model("Event").create([{
            "name": f"Keynote {mode}", "state": "Published", "mode": mode, "timezone": tz,
            "location": "Hall 2", "date_begin": BEGIN, "date_end": BEGIN.replace(hour=23),
        }]))[0]

    async def test_in_person_event_shows_its_own_zone_labelled(self):
        event = await self._event()
        zone, labelled = event.display_zone(resolve_timezone("America/New_York"))
        self.assertEqual(str(zone), "Australia/Sydney")
        self.assertTrue(labelled)
        text = format_datetime(BEGIN, "en_AU", zone, "full", with_zone=labelled)
        self.assertIn("11 November 2026", text)
        self.assertIn("9:00", text)
        self.assertIn("AEDT", text)

    async def test_online_event_shows_the_readers_clock(self):
        event = await self._event(mode="Online")
        reader = resolve_timezone("Europe/London")
        zone, labelled = event.display_zone(reader)
        self.assertIs(zone, reader)
        self.assertFalse(labelled)

    async def test_online_event_with_unknown_reader_falls_back_to_its_zone(self):
        event = await self._event(mode="Online")
        zone, labelled = event.display_zone(None)
        self.assertEqual(str(zone), "Australia/Sydney")
        self.assertTrue(labelled)

    async def test_printed_badge_carries_the_local_day(self):
        event = await self._event()
        contact = await get_model("Contact").create(name="Sam Rivers")
        reg = (await get_model("Registration").create([{
            "event": event.id, "attendee": contact.id, "state": "Confirmed", "source": "Backend",
        }]))[0]
        data = await reg.report_badge_data()
        self.assertIn("11", data["event_date"], "the Sydney day, not the UTC one")
