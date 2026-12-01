# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Sound field-reference check for every approvals report body (+ render on demo data)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.report_smoke import render_all_reports, validate_report_bodies


class ApprovalsReportSmokeTest(TestCase):
    async def test_approvals_report_bodies_reference_real_fields(self):
        _checked, failures = await validate_report_bodies(self.env, only_module="approvals")
        assert not failures, "approvals report bodies reference fields that no longer exist:\n  " + "\n  ".join(failures)

    async def test_approvals_reports_render(self):
        _rendered, failures = await render_all_reports(self.env, only_module="approvals")
        assert not failures, "approvals reports failed to render:\n  " + "\n  ".join(failures)
