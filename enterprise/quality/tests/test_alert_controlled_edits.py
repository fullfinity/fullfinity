# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The closed-alert freeze (QualityAlert._controlled_edits).

Run as a real role: the harness's ambient elevate() bypasses every freeze.

Run with:
    ./fullfinity-server -c config.yaml test --module quality -k "controlled_edits"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestClosedAlertControlledEdits(TestCase):
    async def setUp(self):
        self.Alert = get_model("QualityAlert")
        self.product = await get_model("Product").create(name="NCR Product")

    async def _alert(self):
        return (await self.Alert.create(title="Cracked housing", severity="High",
                                        product=self.product))[0]

    async def test_working_an_alert_to_solved_is_allowed(self):
        """Every step a user takes on an open alert — writing the findings, starting it,
        solving it — passes; the freeze only begins once it is closed."""
        alert = await self._alert()
        async with self.act_as_role("inventory_user_group"):
            await self.Alert.update([alert], root_cause="Mould wear", corrective_action="Re-tool")
            alert = await self.Alert.filter(id=alert.id).first()
            await alert.action_in_progress()
            alert = await self.Alert.filter(id=alert.id).first()
            await alert.action_solve()
        alert = await self.Alert.filter(id=alert.id).first()
        self.assertEqual((alert.state, alert.root_cause), ("Solved", "Mould wear"))

    async def test_closed_alert_cannot_be_edited_or_deleted(self):
        for close in ("action_solve", "action_cancel"):
            alert = await self._alert()
            if close == "action_solve":
                await alert.action_solve()
            else:
                await alert.action_cancel()
            alert = await self.Alert.filter(id=alert.id).first()
            async with self.act_as_role("inventory_manager_group"):
                with self.assertRaises(UserError):
                    await self.Alert.update([alert], corrective_action="Changed after the fact")
                with self.assertRaises(UserError):
                    await self.Alert.delete([alert])
            alert = await self.Alert.filter(id=alert.id).first()
            self.assertIsNotNone(alert)
            self.assertFalse(alert.corrective_action)
