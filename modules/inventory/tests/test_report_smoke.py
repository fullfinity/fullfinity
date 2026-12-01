# SPDX-License-Identifier: Apache-2.0
"""Render + SOUND field-reference check every inventory report — catches template/data_method render
breaks AND report-body field references that no longer resolve (even ones that render empty)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.report_smoke import render_all_reports, validate_report_bodies


class InventoryReportSmokeTest(TestCase):
    async def test_inventory_reports_render(self):
        _rendered, render_failures = await render_all_reports(self.env, only_module="inventory")
        assert not render_failures, "inventory reports failed to render:\n  " + "\n  ".join(render_failures)

    async def test_inventory_report_bodies_reference_real_fields(self):
        _checked, body_failures = await validate_report_bodies(self.env, only_module="inventory")
        assert not body_failures, "inventory report bodies reference fields that no longer exist:\n  " + "\n  ".join(body_failures)
