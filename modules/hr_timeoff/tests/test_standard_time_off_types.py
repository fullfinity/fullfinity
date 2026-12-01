# SPDX-License-Identifier: Apache-2.0
"""The standard time off types every install ships, and how a pack's own type replaces one.

Also the fixture for the `ship_standard_time_off_types` data migration (ledger id 8).

Run: ./fullfinity-server -c config.yaml test --module hr_timeoff -k standard_time_off_types
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.hr_timeoff.migrations import SHIPPED_REPLACEMENTS, ship_standard_time_off_types

STANDARD = ("hr_timeoff_type_annual", "hr_timeoff_type_sick", "hr_timeoff_type_unpaid")


class TestStandardTimeOffTypes(TestCase):
    async def _standard(self):
        rows = await get_model("TimeOffType").filter(identifier__in=list(STANDARD)).include_archived().all()
        return {r.identifier: r for r in rows}

    async def test_every_install_ships_an_accruing_annual_leave(self):
        # data/, not demo/: loaded on a production install with no country pack, so the
        # leave liability has a type to measure from day one.
        standard = await self._standard()
        self.assertEqual(set(standard), set(STANDARD))
        annual = standard["hr_timeoff_type_annual"]
        self.assertTrue(annual.is_paid)
        self.assertTrue(annual.accrue_liability, "accumulating paid leave is owed while untaken")
        self.assertFalse(standard["hr_timeoff_type_sick"].accrue_liability, "sick leave lapses")
        self.assertFalse(standard["hr_timeoff_type_unpaid"].is_paid)
        self.assertFalse(standard["hr_timeoff_type_unpaid"].accrue_liability)

    async def test_a_standard_type_is_active_unless_something_replaces_it(self):
        # With no pack and no demo nothing replaces them, so they are the database's types;
        # where a pack or the demo ships its own, that one stands in and the unused
        # standard type is archived — one Annual, never two.
        TimeOffType = get_model("TimeOffType")
        for ident, leave_type in (await self._standard()).items():
            replacers = await TimeOffType.filter(replaces=leave_type.id, active=True).all()
            if replacers:
                self.assertFalse(leave_type.active, f"{ident} is replaced and unused, so archived")
            else:
                self.assertTrue(leave_type.active, f"{ident} has no replacement, so it is in use")

    async def test_the_liability_always_has_an_active_accruing_type(self):
        accruing = await get_model("TimeOffType").filter(accrue_liability=True, is_paid=True).all()
        self.assertTrue(accruing, "some active paid type must accrue the leave liability")

    async def test_a_data_file_replacement_archives_only_an_unused_type(self):
        TimeOffType = get_model("TimeOffType")
        sfx = uuid.uuid4().hex[:4]
        unused = await TimeOffType.create(name=f"Generic {sfx}", is_paid=True)
        used = await TimeOffType.create(name=f"Booked {sfx}", is_paid=True)
        employee = await get_model("Employee").create(name=f"E {sfx}")
        await get_model("TimeOffLedger").create(
            employee=employee.id, time_off_type=used.id, date=date(2024, 1, 1),
            quantity=5, source="Allocation",
        )
        for target in (unused, used):
            await TimeOffType.create(
                name=f"Statutory {sfx}", is_paid=True, replaces=target.id, ctx={"from_data_file": True}
            )
        self.assertFalse((await TimeOffType.filter(id=unused.id).include_archived().first()).active)
        # Its balances are real: only the company decides to retire it.
        self.assertTrue((await TimeOffType.filter(id=used.id).first()).active)

    async def test_a_person_creating_a_type_retires_nothing(self):
        # Their company selection hides other companies' bookings, so the "unused" probe
        # cannot be trusted outside a data file's install.
        TimeOffType = get_model("TimeOffType")
        target = await TimeOffType.create(name=f"Generic {uuid.uuid4().hex[:4]}", is_paid=True)
        await TimeOffType.create(name=f"Mine {uuid.uuid4().hex[:4]}", is_paid=True, replaces=target.id)
        self.assertTrue((await TimeOffType.filter(id=target.id).first()).active)


class TestShipStandardTimeOffTypesMigration(TestCase):
    async def test_an_existing_database_gains_the_standard_types_without_duplicates(self):
        TimeOffType = get_model("TimeOffType")
        # As an existing database stands before the upgrade: its pack/demo types exist with
        # no `replaces`, and the standard types do not exist yet.
        legacy = await TimeOffType.filter(identifier__in=list(SHIPPED_REPLACEMENTS)).include_archived().all()
        if legacy:
            await TimeOffType.update(legacy, replaces=None)
        standard = await TimeOffType.filter(identifier__in=list(STANDARD)).include_archived().all()
        if standard:
            await TimeOffType.delete(standard)
        self.assertFalse(await TimeOffType.filter(identifier__in=list(STANDARD)).include_archived().all())

        await ship_standard_time_off_types(self.env)

        after = {
            t.identifier: t
            for t in await TimeOffType.filter(identifier__in=list(STANDARD)).include_archived().all()
        }
        self.assertEqual(set(after), set(STANDARD))
        self.assertTrue(after["hr_timeoff_type_annual"].accrue_liability)
        for old in legacy:
            fresh = await TimeOffType.filter(id=old.id).include_archived().first()
            target = after[SHIPPED_REPLACEMENTS[old.identifier]]
            self.assertEqual(fresh.replaces_id, target.id)
            if fresh.active:
                self.assertFalse(target.active, f"{old.identifier} already plays that part")
        # Replays safely: nothing is created or linked twice.
        await ship_standard_time_off_types(self.env)
        self.assertEqual(
            len(await TimeOffType.filter(identifier__in=list(STANDARD)).include_archived().all()), len(STANDARD)
        )
