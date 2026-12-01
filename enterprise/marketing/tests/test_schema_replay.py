# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fixture tests for marketing `data` ledger hooks (schema_changes.yaml)."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.marketing.migrations import settle_automation_targets


class SettleAutomationTargetsTest(TestCase):
    """`data` id=3: Target Model is required and the Dedup Field must be a text field of it.

    An automation with no target ran on Leads without saying so; the typed Dedup Field
    defaulted to `email`, which Leads do not have.
    """

    async def setUp(self):
        await super().setUp()
        # A database from before the change: the column still takes a blank target.
        await self.execute_ddl("ALTER TABLE automation ALTER COLUMN target_model_id DROP NOT NULL")

    async def tearDown(self):
        await self.env.conn.execute("DELETE FROM automation WHERE target_model_id IS NULL")
        await self.execute_ddl("ALTER TABLE automation ALTER COLUMN target_model_id SET NOT NULL")
        await super().tearDown()

    async def _legacy(self, name, target=None, unique_field=None):
        """An automation as the old code could leave it. Both states are refused at save now,
        so the row is put back with SQL."""
        contacts = await get_model("ModelRegistry").filter(model="Contact").first()
        Automation = get_model("Automation")
        auto = (await Automation.create(name=name, target_model=contacts.id))[0]
        await Automation.flush("Automation")
        await self.env.conn.execute(
            "UPDATE automation SET target_model_id = $1, unique_field = $2 WHERE id = $3",
            target, unique_field, auto.id,
        )
        return auto.id

    async def _reread(self, auto_id):
        await get_model("Automation").flush("Automation")
        rows = await self.env.conn.fetch(
            "SELECT m.model, a.unique_field FROM automation a "
            "LEFT JOIN modelregistry m ON m.id = a.target_model_id WHERE a.id = $1",
            auto_id,
        )
        return rows[0]["model"], rows[0]["unique_field"]

    async def test_a_blank_target_becomes_leads_and_a_field_leads_lack_is_cleared(self):
        auto_id = await self._legacy("Legacy blank", unique_field="email")
        await settle_automation_targets(None)
        self.assertEqual(await self._reread(auto_id), ("CrmLead", None))

    async def test_a_valid_dedup_field_is_kept(self):
        contacts = await get_model("ModelRegistry").filter(model="Contact").first()
        auto_id = await self._legacy("Legacy valid", target=contacts.id, unique_field="email")
        await settle_automation_targets(None)
        self.assertEqual(await self._reread(auto_id), ("Contact", "email"))

    async def test_an_unknown_dedup_field_on_a_set_target_is_cleared(self):
        contacts = await get_model("ModelRegistry").filter(model="Contact").first()
        auto_id = await self._legacy("Legacy typo", target=contacts.id, unique_field="emial")
        await settle_automation_targets(None)
        self.assertEqual(await self._reread(auto_id), ("Contact", None))

    async def test_hook_is_idempotent(self):
        auto_id = await self._legacy("Legacy twice", unique_field="email")
        await settle_automation_targets(None)
        await settle_automation_targets(None)
        self.assertEqual(await self._reread(auto_id), ("CrmLead", None))
