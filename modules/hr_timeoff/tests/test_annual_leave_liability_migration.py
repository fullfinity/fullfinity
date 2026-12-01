# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `flag_shipped_annual_leave_as_liability` data migration.

Time-off types gained `accrue_liability`. The annual-leave seeds are `apply_once`, so the
corrected data files reach only new databases; existing ones flag the shipped annual-leave
types here, and leave every type the customer created alone.

Run: ./fullfinity-server -c config.yaml test --module hr_timeoff -k annual_leave_liability
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.hr_timeoff.migrations import flag_shipped_annual_leave_as_liability


class TestAnnualLeaveLiabilityMigration(TestCase):
    async def test_flags_the_shipped_annual_leave_only(self):
        TimeOffType = get_model("TimeOffType")
        shipped = await TimeOffType.filter(identifier="demo_hr_timeoff_type_annual").first()
        if shipped is None:
            shipped = await TimeOffType.create(
                name="Annual", identifier="demo_hr_timeoff_type_annual", is_paid=True
            )
        # As an existing database carries it: the new column backfilled to False.
        await TimeOffType.update([shipped], accrue_liability=False)
        own = await TimeOffType.create(name=f"Study {uuid.uuid4().hex[:4]}", is_paid=True)

        await flag_shipped_annual_leave_as_liability(self.env)

        self.assertTrue((await TimeOffType.filter(id=shipped.id).first()).accrue_liability)
        self.assertFalse((await TimeOffType.filter(id=own.id).first()).accrue_liability)

    async def test_sick_and_unpaid_stay_unflagged(self):
        TimeOffType = get_model("TimeOffType")
        for ident in ("demo_hr_timeoff_type_sick", "demo_hr_timeoff_type_unpaid"):
            leave_type = await TimeOffType.filter(identifier=ident).first()
            if leave_type is not None:
                self.assertFalse(leave_type.accrue_liability, f"{ident} must not accrue a liability")
