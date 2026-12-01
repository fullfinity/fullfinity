# SPDX-License-Identifier: Apache-2.0
"""Fixture for the appointments `complex` ledger entry: AppointmentType.timezone -> Selection."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.appointments.migrations import appointment_type_timezone_to_selection


class AppointmentTypeTimezoneToSelectionTest(TestCase):
    """A typed IANA zone becomes its choice; anything else becomes UTC."""

    async def test_typed_zone_becomes_its_choice_and_junk_becomes_utc(self):
        counter = iter(range(1000))

        async def make():
            n = next(counter)
            return (await get_model("AppointmentType").create(
                name=f"Replay {n}", slug=f"replay-{n}", duration=30,
            ))[0]
        await self.assert_narrow_to_selection_hook(
            appointment_type_timezone_to_selection, "AppointmentType", "timezone", make,
            legacy="Europe/London", expected="Europe/London",
            fallback_legacy="GMT+1 (London)", fallback_expected="UTC",
        )
