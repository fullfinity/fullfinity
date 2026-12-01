# SPDX-License-Identifier: Apache-2.0
"""End-to-end report rendering for financial documents: the draft watermark."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.reports import generate_pdf_bytes


class TestFinancialDocumentReport(TestCase):
    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

    async def _report(self):
        return await get_model("ReportAction").filter(identifier="financial_document_print").first()

    async def test_draft_watermark_only_on_draft(self):
        FinancialDocument = get_model("FinancialDocument")
        draft = await FinancialDocument.filter(state="Draft").first()
        if not draft:
            self.skipTest("no Draft FinancialDocument demo record")
        report = await self._report()
        self.assertTrue(report.draft_watermark)
        await report.update(report_type="HTML")  # inspect HTML directly; rolled back

        content, _fn, _mt = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[draft.id]
        )
        html = content.decode()
        self.assertIn('class="report-watermark"', html)
        self.assertIn("DRAFT", html)

        posted = await FinancialDocument.filter(state="Posted").first()
        if posted:
            content2, _fn2, _mt2 = await generate_pdf_bytes(
                report_id=report.id, model="FinancialDocument", instance_ids=[posted.id]
            )
            self.assertNotIn('class="report-watermark"', content2.decode())

    async def test_stored_copy_reused_on_reprint(self):
        """With store_copy, the second print returns the byte-identical stored file."""
        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(state="Posted").first()
        if not doc:
            self.skipTest("no Posted FinancialDocument demo record")
        report = await self._report()
        await report.update(store_copy=True)  # rolled back after the test

        first, _f1, _m1 = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[doc.id]
        )
        second, _f2, _m2 = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[doc.id]
        )
        self.assertEqual(first, second)  # reused stored copy, not re-rendered
