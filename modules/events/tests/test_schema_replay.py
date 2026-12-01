# SPDX-License-Identifier: Apache-2.0
"""Fixtures for the events `complex` ledger entries: Event / EventType timezones -> Selection."""

from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now

from fullfinity.modules.events.migrations import (
    event_timezone_to_selection,
    event_type_timezone_to_selection,
)


class EventTimezonesToSelectionTest(TestCase):
    """A typed IANA zone becomes its choice; anything else is cleared."""

    async def test_event_timezone(self):
        counter = iter(range(1000))

        async def make():
            n = next(counter)
            begin = utc_now() + timedelta(days=7)
            return (await get_model("Event").create(
                name=f"Replay {n}", slug=f"replay-{n}", date_begin=begin,
                date_end=begin + timedelta(hours=2),
            ))[0]
        await self.assert_narrow_to_selection_hook(
            event_timezone_to_selection, "Event", "timezone", make,
            legacy="Asia/Kuala_Lumpur", expected="Asia/Kuala Lumpur",
            fallback_legacy="local time", fallback_expected=None,
        )

    async def test_event_type_default_timezone(self):
        async def make():
            return (await get_model("EventType").create(name="Replay"))[0]
        await self.assert_narrow_to_selection_hook(
            event_type_timezone_to_selection, "EventType", "default_timezone", make,
            legacy="Europe/Paris", expected="Europe/Paris",
            fallback_legacy="Paris time", fallback_expected=None,
        )
