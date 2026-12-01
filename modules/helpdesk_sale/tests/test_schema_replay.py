# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for helpdesk_sale `data` ledger hooks (schema_changes.yaml).

Each `data` entry runs a hand-written hook whose correctness is only checkable by example,
so the schema gate requires a fixture that exercises it on a real database.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.modules.helpdesk_sale.migrations import (
    migrate_helpdesk_timesheets,
    retype_rate_per_hour_to_monetary,
)


class MigrateHelpdeskTimesheetsTest(TestCase):
    """`data` id=1: copy legacy HelpdeskTimesheet rows into the unified Timesheet.

    The standalone `helpdesktimesheet` table no longer exists, so the fixture simulates a
    pre-migration DB by re-creating it, seeding a billable row against a real ticket, and
    asserting the hook copies it into `timesheet` with the billable flag carried.
    """

    async def test_legacy_rows_copied(self):
        conn = self.env.conn
        HelpdeskTicket = get_model("HelpdeskTicket")
        HelpdeskTeam = get_model("HelpdeskTeam")
        Timesheet = get_model("Timesheet")

        team = await HelpdeskTeam.filter(name="Support").first()
        if not team:
            team = (await HelpdeskTeam.create(name="Support"))[0]
        ticket = (await HelpdeskTicket.create(name="Replay Ticket", team=team))[0]

        await self.execute_ddl(
            "CREATE TABLE IF NOT EXISTS helpdesktimesheet ("
            "id serial PRIMARY KEY, user_id integer, date date, hours double precision, "
            "description varchar(255), ticket_id integer, is_billable boolean, "
            "invoice_line_id integer, invoiced boolean)"
        )
        try:
            await conn.execute(
                "INSERT INTO helpdesktimesheet "
                "(date, hours, description, ticket_id, is_billable, invoiced) "
                "VALUES (CURRENT_DATE, 2.0, 'legacy support', $1, true, false)",
                ticket.id,
            )

            await migrate_helpdesk_timesheets(self.env)

            rows = await Timesheet.filter(ticket=ticket.id).bypass_cache().all()
            self.assertEqual(len(rows), 1)
            self.assertAlmostEqual(rows[0].hours, 2.0, places=2)
            self.assertTrue(rows[0].is_billable)
        finally:
            await self.execute_ddl("DROP TABLE IF EXISTS helpdesktimesheet")

    async def test_no_op_without_legacy_table(self):
        """A clean no-op when the legacy table is absent (fresh DB / second run)."""
        await migrate_helpdesk_timesheets(self.env)


class RetypeRatePerHourTest(TestCase):
    """`complex` id=3: HelpdeskTicket.rate_per_hour DOUBLE PRECISION -> NUMERIC.

    The current schema already builds the column as NUMERIC, so the fixture simulates a
    pre-migration database by putting it back to double precision, writes a rate through it,
    and asserts the hook both changes the type and carries the value.
    """

    async def _column_type(self):
        row = await self.env.conn.fetchrow(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'helpdeskticket' AND column_name = 'rate_per_hour'"
        )
        return row and row["data_type"]

    async def test_double_precision_becomes_numeric_and_keeps_the_rate(self):
        if not await self._column_type():
            self.skipTest("helpdesk_sale's billing columns are not installed")

        HelpdeskTeam = get_model("HelpdeskTeam")
        team = await HelpdeskTeam.filter(name="Support").first()
        if not team:
            team = (await HelpdeskTeam.create(name="Support"))[0]
        ticket = (await get_model("HelpdeskTicket").create(name="Rate replay", team=team))[0]

        await self.execute_ddl(
            "ALTER TABLE helpdeskticket ALTER COLUMN rate_per_hour TYPE double precision"
        )
        self.assertEqual(await self._column_type(), "double precision")
        await self.env.conn.execute(
            "UPDATE helpdeskticket SET rate_per_hour = 85.5 WHERE id = $1", ticket.id
        )

        await retype_rate_per_hour_to_monetary(self.env)

        self.assertEqual(await self._column_type(), "numeric")
        kept = await self.env.conn.fetchrow(
            "SELECT rate_per_hour FROM helpdeskticket WHERE id = $1", ticket.id
        )
        self.assertEqual(float(kept["rate_per_hour"]), 85.5)

    async def test_a_second_run_is_a_no_op(self):
        if not await self._column_type():
            self.skipTest("helpdesk_sale's billing columns are not installed")
        # Already NUMERIC (the shape every fresh database is built in) — the guard returns.
        await retype_rate_per_hour_to_monetary(self.env)
        self.assertEqual(await self._column_type(), "numeric")
