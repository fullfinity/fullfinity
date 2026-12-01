# SPDX-License-Identifier: Apache-2.0
"""End-to-end report rendering for sale orders: filename patterns, HTML output, bulk print."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.reports import generate_pdf_bytes, _sanitize_filename


class TestSaleOrderReport(TestCase):
    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

    async def _report(self):
        return await get_model("ReportAction").filter(identifier="sale_order_print").first()

    async def _order(self):
        return await get_model("SaleOrder").filter().first()

    async def test_filename_pattern_single_record(self):
        order = await self._order()
        if not order:
            self.skipTest("no SaleOrder demo record")
        report = await self._report()
        content, filename, media_type = await generate_pdf_bytes(
            report_id=report.id, model="SaleOrder", instance_ids=[order.id]
        )
        # Filenames are built through the engine's sanitizer, so compare against the
        # sanitized expectation rather than a raw f-string.
        expected = f"{_sanitize_filename(f'Sale Order {order.name}')}.pdf"
        self.assertEqual(filename, expected)
        self.assertEqual(media_type, "application/pdf")
        self.assertEqual(content[:5], b"%PDF-")

    async def test_html_report_type(self):
        order = await self._order()
        if not order:
            self.skipTest("no SaleOrder demo record")
        report = await self._report()
        await report.update(report_type="HTML")  # rolled back after the test
        content, filename, media_type = await generate_pdf_bytes(
            report_id=report.id, model="SaleOrder", instance_ids=[order.id]
        )
        self.assertEqual(media_type, "text/html; charset=utf-8")
        self.assertTrue(filename.endswith(".html"))
        self.assertIn(b"<html", content.lower())

    async def test_bulk_print_falls_back_to_report_name(self):
        orders = await get_model("SaleOrder").filter().limit(2).all()
        if len(orders) < 2:
            self.skipTest("need 2 SaleOrder demo records")
        report = await self._report()
        _content, filename, _mt = await generate_pdf_bytes(
            report_id=report.id, model="SaleOrder", instance_ids=[o.id for o in orders]
        )
        self.assertEqual(filename, "Print Quote Order.pdf")  # '/' sanitized to a space

    async def test_document_direction_follows_the_customers_language(self):
        """A report already renders in the CUSTOMER's language — the document has to be laid
        out in that language's direction too.

        Before this, an Arabic customer's order arrived as Arabic text inside a hardcoded
        `<html lang="en">` with no `dir` at all: the words were translated and nothing else
        was, so the letterhead, the table column order and every indent stayed English. The
        LTR half of this test is not decoration — `dir` is emitted unconditionally now, so
        without it a regression that hardcodes `rtl` would still pass.
        """
        order = await self._order()
        if not order:
            self.skipTest("no SaleOrder demo record")
        await order.fetch_related("contact")
        if not order.contact:
            self.skipTest("demo SaleOrder has no contact to carry a language")

        report = await self._report()
        await report.update(report_type="HTML")  # rolled back after the test

        async def render():
            content, _filename, _media = await generate_pdf_bytes(
                report_id=report.id, model="SaleOrder", instance_ids=[order.id]
            )
            return content.decode("utf-8")

        self.assertIn('dir="ltr"', await render())

        # Seeded languages ship disabled until an admin enables one, so this also pins that
        # the direction lookup reaches past the archived filter — a contact can carry a
        # language nobody has switched on for the UI.
        arabic = await get_model("Language").filter(code__eq="ar").include_archived().first()
        self.assertIsNotNone(arabic, "core seeds an Arabic language record")

        # The parent contact's language wins over the contact's own (a branch office prints
        # in the group's language), so set both — otherwise this asserts nothing on a demo
        # contact that happens to have a parent.
        await order.contact.fetch_related("parent")
        if order.contact.parent:
            await order.contact.parent.update(language=arabic.id)
        await order.contact.update(language=arabic.id)

        html = await render()
        self.assertIn('lang="ar"', html)
        self.assertIn('dir="rtl"', html)

    async def test_company_logo_is_embedded_in_the_letterhead(self):
        """A company with a logo prints that logo, not the placeholder.

        `Company.image` is a `File` field, so the column holds an Attachment id — the bytes
        live at a content-addressed filestore location only the filestore seam can work
        out. The letterhead used to join that integer onto a directory path, which raises
        before the placeholder fallback below it is ever reached; nothing caught it because no
        report test had ever set a company logo. So this test sets one.
        """
        order = await self._order()
        if not order:
            self.skipTest("no SaleOrder demo record")
        report = await self._report()
        await report.update(report_type="HTML")  # rolled back after the test

        admin = await self.ensure_admin_user()
        await admin.fetch_related("default_company")
        company = admin.default_company
        if not company:
            self.skipTest("admin user has no default company")
        # A 1x1 PNG, uploaded the way the form does it — the File field creates the Attachment
        # and writes the bytes, so this exercises the real storage path rather than a stub.
        payload = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        await company.update(image=f"logo.png;image/png;base64,{payload}")

        content, _filename, _media = await generate_pdf_bytes(
            report_id=report.id, model="SaleOrder", instance_ids=[order.id]
        )
        html = content.decode("utf-8")
        # The placeholder logo is also a PNG data URI, so assert on THIS logo's bytes —
        # otherwise the fallback would satisfy the test.
        self.assertIn(payload, html)
