# SPDX-License-Identifier: Apache-2.0
"""Renewal reminders resolve their activity type by identifier, and an existing database's
by-name "Reminder" type is adopted, never duplicated. Fixture for fleet ledger entry 1.

Run: ./fullfinity-server -c config.yaml test --module fleet -k test_reminder_activity_type
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.fleet.migrations import adopt_reminder_activity_type, SHIPPED


class TestAdoptReminderActivityType(TestCase):
    async def _minted(self):
        """What the old by-name `get_or_create` left behind: a Reminder with no identifier."""
        conn = type(self).env.conn
        return await conn.fetchval(
            "INSERT INTO activitytype (name, icon, default_scheduled_date, action_type, active, created_date, updated_date) "
            "VALUES ('Reminder', 'Bell', 0, 'None', true, now(), now()) RETURNING id"
        )

    async def test_minted_type_is_merged_into_the_shipped_one(self):
        conn = type(self).env.conn
        shipped = await conn.fetchval("SELECT id FROM activitytype WHERE identifier = $1", SHIPPED)
        self.assertIsNotNone(shipped, "fleet ships its reminder type in data/")
        minted = await self._minted()
        contact = await get_model("Contact").create(name="Fleet Owner")
        admin = await self.ensure_admin_user()
        activity = await get_model("Activity").create(
            name="Renew insurance", activity_type=minted, model="Contact", record=contact.id,
            assigned_to=admin.id,
        )

        await adopt_reminder_activity_type(type(self).env)

        self.assertIsNone(await conn.fetchval("SELECT id FROM activitytype WHERE id = $1", minted))
        self.assertEqual(
            await conn.fetchval("SELECT activity_type_id FROM activity WHERE id = $1", activity.id), shipped
        )

    async def test_minted_type_is_adopted_when_nothing_shipped_yet(self):
        """`-u` replays the ledger BEFORE data load: the minted row takes the identifier, so
        the apply_once data record finds it and does not add a second Reminder."""
        conn = type(self).env.conn
        await conn.execute("UPDATE activitytype SET identifier = NULL, name = 'Old Reminder' WHERE identifier = $1", SHIPPED)
        minted = await self._minted()

        await adopt_reminder_activity_type(type(self).env)

        self.assertEqual(await conn.fetchval("SELECT identifier FROM activitytype WHERE id = $1", minted), SHIPPED)

    async def test_resolves_by_identifier_after_a_rename(self):
        ActivityType = get_model("ActivityType")
        shipped = await ActivityType.filter(identifier=SHIPPED).first()
        await shipped.update(name="Contract Reminder")
        resolved = await get_model("VehicleContract")._reminder_activity_type()
        self.assertEqual(resolved.id, shipped.id)
