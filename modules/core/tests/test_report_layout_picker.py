# SPDX-License-Identifier: Apache-2.0
"""The company Report Layout picker offers company skins only.

"Standalone (Full Bleed)" is a Layout so certificates, labels and badges can name it, but it
has no letterhead: picked as the company layout it silently strips the header and footer
from every invoice and order. It used to be offered there anyway.

Run: ./fullfinity-server -c config.yaml test --module core -k test_report_layout_picker
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase


class TestReportLayoutPicker(TestCase):
    async def _offered(self):
        field = get_model("Configuration")._fields["report_layout"]
        q = eval_q(field.filter)
        return {r.identifier for r in await get_model("ReportTemplate").filter(q).all()}

    async def test_standalone_is_not_a_company_layout(self):
        offered = await self._offered()
        self.assertIn("company_standard_layout", offered)
        self.assertNotIn("layout_standalone", offered)

    async def test_it_still_exists_for_the_documents_that_use_it(self):
        self.assertIsNotNone(
            await get_model("ReportTemplate").filter(identifier="layout_standalone").first()
        )
