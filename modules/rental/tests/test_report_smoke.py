# SPDX-License-Identifier: Apache-2.0
"""Sound field-reference check for every rental report body (+ render on demo data).

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_report_smoke
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.report_smoke import render_all_reports, validate_report_bodies


class RentalReportSmokeTest(TestCase):
    async def test_rental_report_bodies_reference_real_fields(self):
        _checked, failures = await validate_report_bodies(self.env, only_module="rental")
        assert not failures, "rental report bodies reference fields that no longer exist:\n  " + "\n  ".join(failures)

    async def test_rental_reports_render(self):
        _rendered, failures = await render_all_reports(self.env, only_module="rental")
        assert not failures, "rental reports failed to render:\n  " + "\n  ".join(failures)
