# SPDX-License-Identifier: Apache-2.0
"""Render + SOUND field-reference check every mrp report — catches template/data_method render
breaks AND report-body field references that no longer resolve (even ones that render empty)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.report_smoke import render_all_reports, validate_report_bodies


class MrpReportSmokeTest(TestCase):
    async def test_mrp_reports_render(self):
        _rendered, render_failures = await render_all_reports(self.env, only_module="mrp")
        assert not render_failures, "mrp reports failed to render:\n  " + "\n  ".join(render_failures)

    async def test_mrp_report_bodies_reference_real_fields(self):
        _checked, body_failures = await validate_report_bodies(self.env, only_module="mrp")
        assert not body_failures, "mrp report bodies reference fields that no longer exist:\n  " + "\n  ".join(body_failures)
