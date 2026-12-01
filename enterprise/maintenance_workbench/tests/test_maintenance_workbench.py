# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Maintenance Workbench (offline technician client) tests.

Covers the bootstrap scoping (a technician's open assigned requests), the idempotent
visit sync, the on-site timer booking actual hours, meter-reading capture against the
equipment, and closing a request through a done stage (equipment state reconciled).
"""

from datetime import datetime, timedelta, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TestMaintenanceWorkbench(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tech = await cls.ensure_admin_user()
        Stage = get_model("MaintenanceStage")
        cls.open_stage = await Stage.filter(is_done=False).order_by("sequence ASC").first()
        cls.done_stage = await Stage.filter(is_done=True, is_scrap=False).order_by("sequence ASC").first()

    async def _equipment(self, **extra):
        vals = dict(name="Test Chiller", meter_unit="Hours")
        vals.update(extra)
        return await get_model("Equipment").create(**vals)

    async def _request(self, **extra):
        equipment = await self._equipment()
        vals = dict(name="Service chiller", equipment=equipment, technician=self.tech,
                    stage=self.open_stage, scheduled_date=_now())
        vals.update(extra)
        return await get_model("MaintenanceRequest").create(**vals)

    async def _reload(self, request):
        return await get_model("MaintenanceRequest").filter(id=request.id).first()

    # ------------------------------------------------------------ bootstrap
    async def test_bootstrap_returns_assigned_open_jobs(self):
        self.act_as(self.tech)
        request = await self._request()
        data = await get_model("MaintenanceRequest").kiosk_bootstrap()
        ids = [j["id"] for j in data["jobs"]]
        self.assertIn(request.id, ids)
        self.assertTrue(any(s["is_done"] for s in data["stages"]))
        self.assertIn("require_photos", data["config"])
        job = next(j for j in data["jobs"] if j["id"] == request.id)
        self.assertEqual(job["equipment"]["display_name"], "Test Chiller")
        self.assertEqual(job["meter_unit"], "Hours")

    async def test_bootstrap_excludes_closed(self):
        self.act_as(self.tech)
        request = await self._request()
        await request.update(stage=self.done_stage)
        data = await get_model("MaintenanceRequest").kiosk_bootstrap()
        self.assertNotIn(request.id, [j["id"] for j in data["jobs"]])

    # ------------------------------------------------------------ timer
    async def test_timer_books_worked_hours(self):
        request = await self._request()
        Req = get_model("MaintenanceRequest")
        started = (_now() - timedelta(hours=2)).isoformat()
        await Req.kiosk_sync(request.id, "v-start", {"work_started": started, "work_ended": None})
        await Req.kiosk_sync(request.id, "v-stop", {"work_ended": _now().isoformat()})
        request = await self._reload(request)
        self.assertAlmostEqual(request.worked_hours, 2.0, places=1)

    # ------------------------------------------------------------ idempotency
    async def test_sync_is_idempotent(self):
        request = await self._request()
        Req = get_model("MaintenanceRequest")
        patch = {"meter_reading": 1234.0}
        await Req.kiosk_sync(request.id, "v-meter", patch)
        await Req.kiosk_sync(request.id, "v-meter", patch)  # replay
        readings = await get_model("EquipmentMeterReading").filter(
            equipment=request.equipment_id, value=1234.0,
        ).count()
        self.assertEqual(readings, 1, "a replayed visit must not double-record")

    # ------------------------------------------------------------ meter
    async def test_meter_reading_captured(self):
        request = await self._request()
        Req = get_model("MaintenanceRequest")
        await Req.kiosk_sync(request.id, "v-m1", {"meter_reading": 500.0})
        await request.fetch_related("equipment")
        equipment = await get_model("Equipment").filter(id=request.equipment_id).first()
        self.assertAlmostEqual(equipment.meter_reading, 500.0, places=1)

    # ------------------------------------------------------------ signature gate
    async def test_signature_gate_blocks_close(self):
        self.act_as(self.tech)
        request = await self._request()
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("maintenance_workbench_require_signature", True, request.company_id)
        Req = get_model("MaintenanceRequest")
        # No signature → the closing stage move is refused server-side.
        with self.assertRaises(UserError):
            await Req.kiosk_sync(request.id, "v-nosig", {"stage": self.done_stage.id})
        request = await self._reload(request)
        await request.fetch_related("stage")
        self.assertFalse(request.stage.is_done, "must not have closed without a signature")
        # With a signature it closes.
        await Req.kiosk_sync(request.id, "v-sig", {
            "signature": "data:image/png;base64,AAAA", "signed_by": "Tech A",
            "stage": self.done_stage.id,
        })
        request = await self._reload(request)
        await request.fetch_related("stage")
        self.assertTrue(request.stage.is_done)
        self.assertEqual(request.signed_by, "Tech A")

    # ------------------------------------------------------------ config-save footgun
    async def test_partial_config_save_does_not_uninstall_apps(self):
        """A settings save that did NOT submit an install-toggle must leave that toggle's
        app installed. Regression for the crash where saving one tab's Booleans uninstalled
        an app (dropship) whose toggle wasn't part of the submitted form."""
        Configuration = get_model("Configuration")
        Module = get_model("Module")
        wb = await Module.filter(identifier="maintenance_workbench").first()
        self.assertEqual(wb.state, "Installed")

        # Simulate the form submitting ONLY an unrelated Boolean (the technician-signature
        # switch), like saving a single tab. The workbench install-toggle is not submitted.
        cfg = await Configuration.new({"maintenance_workbench_require_signature": True})
        cfg._provided_fields = {"maintenance_workbench_require_signature"}
        await cfg.action_save()

        wb = await Module.filter(identifier="maintenance_workbench").first()
        self.assertEqual(wb.state, "Installed", "an unsubmitted toggle must not uninstall its app")

    # ------------------------------------------------------------ close
    async def test_close_through_stage_syncs_equipment(self):
        request = await self._request(maintenance_type="Corrective")
        # An open corrective request drives the equipment Under Maintenance.
        equipment = await get_model("Equipment").filter(id=request.equipment_id).first()
        self.assertEqual(equipment.state, "Under Maintenance")

        Req = get_model("MaintenanceRequest")
        await Req.kiosk_sync(request.id, "v-done", {
            "work_performed": "Replaced compressor", "stage": self.done_stage.id,
        })
        request = await self._reload(request)
        await request.fetch_related("stage")
        self.assertTrue(request.stage.is_done)
        self.assertEqual(request.work_performed, "Replaced compressor")
        self.assertIsNotNone(request.close_date)
        equipment = await get_model("Equipment").filter(id=request.equipment_id).first()
        self.assertEqual(equipment.state, "Operational")
