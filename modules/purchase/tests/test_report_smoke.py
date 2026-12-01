# SPDX-License-Identifier: Apache-2.0
"""Sound field-reference check for every purchase report body (+ render on demo data)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.report_smoke import render_all_reports, validate_report_bodies


class PurchaseReportSmokeTest(TestCase):
    async def test_purchase_report_bodies_reference_real_fields(self):
        _checked, failures = await validate_report_bodies(self.env, only_module="purchase")
        assert not failures, "purchase report bodies reference fields that no longer exist:\n  " + "\n  ".join(failures)

    async def test_purchase_reports_render(self):
        _rendered, failures = await render_all_reports(self.env, only_module="purchase")
        assert not failures, "purchase reports failed to render:\n  " + "\n  ".join(failures)
