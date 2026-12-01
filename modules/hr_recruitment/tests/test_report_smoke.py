# SPDX-License-Identifier: Apache-2.0
"""Sound field-reference check for every hr_recruitment report body (+ render on demo data)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.report_smoke import render_all_reports, validate_report_bodies


class HrRecruitmentReportSmokeTest(TestCase):
    async def test_hr_recruitment_report_bodies_reference_real_fields(self):
        _checked, failures = await validate_report_bodies(self.env, only_module="hr_recruitment")
        assert not failures, "hr_recruitment report bodies reference fields that no longer exist:\n  " + "\n  ".join(failures)

    async def test_hr_recruitment_reports_render(self):
        _rendered, failures = await render_all_reports(self.env, only_module="hr_recruitment")
        assert not failures, "hr_recruitment reports failed to render:\n  " + "\n  ".join(failures)
