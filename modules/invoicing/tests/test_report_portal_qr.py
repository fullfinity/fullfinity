# SPDX-License-Identifier: Apache-2.0
"""The "scan to view online" QR printed on an invoice.

Two halves: the `report_portal_qr` data_method that resolves the magic link (and refuses
to for a document the portal does not publish), and the rendered report actually carrying
the image — a template guard that silently swallowed the block would leave the data_method
green and the paper blank.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_report_portal_qr
"""

from fullfinity.engine.base import get_model, elevate
from fullfinity.engine.middleware import set_param
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.engine.testing import TestCase

BASE_URL = "https://erp.example.com"


class FinancialDocumentPortalQrTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        FinancialDocument = get_model("FinancialDocument")

        with elevate():
            # Borrow company/journal/currency from any demo invoice so we don't have to
            # stand up the whole accounting chart just to create a document.
            template = (
                await FinancialDocument.filter(type="Customer Invoice")
                .prefetch_related("company", "journal", "currency")
                .first()
            )
            assert template is not None, (
                "no demo FinancialDocument to borrow company/journal/currency from — "
                "test DB should have demo=true"
            )
            cls.template = template
            cls.customer = await get_model("Contact").create(
                name="Invoice QR Customer", entity_type="Company", is_customer=True
            )

    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            await admin.update(default_company=self.template.company.id)
        self.act_as(admin)
        await set_param("base_url", BASE_URL)

    async def _document(self, doc_type="Customer Invoice"):
        return (await get_model("FinancialDocument").create(
            type=doc_type,
            contact=self.customer.id,
            company=self.template.company.id,
            journal=self.template.journal.id,
            currency=self.template.currency.id,
        ))[0]

    # -- resolving the URL ----------------------------------------------------

    async def test_a_customer_invoice_resolves_a_portal_url(self):
        doc = await self._document()

        url = (await doc.report_portal_qr())["portal_url"]

        self.assertIn("/portal/access/", url)
        access = await get_model("PortalAccess").filter(token=url.rsplit("/", 1)[-1]).first()
        self.assertEqual(access.model, "FinancialDocument")
        self.assertEqual(access.record_id, doc.id)
        self.assertEqual(access.contact_id, self.customer.id)

    async def test_a_vendor_bill_prints_no_qr(self):
        """The portal publishes customer invoices and credit notes only. A bill goes to a
        supplier, who is not a portal customer — printing them a "view it online" code
        would point at a page the portal never lists."""
        bill = await self._document(doc_type="Vendor Bill")

        self.assertIsNone((await bill.report_portal_qr())["portal_url"])

    async def test_a_credit_note_prints_a_qr(self):
        """The other half of the type gate: refusing everything would pass the test above
        while quietly dropping the QR from a document that should carry it."""
        note = await self._document(doc_type="Credit Note")

        self.assertIsNotNone((await note.report_portal_qr())["portal_url"])

    # No "an invoice with no customer prints no QR" test: `contact` is required on
    # FinancialDocument, so that state cannot exist here. `document_url` still returns None
    # for a contact-less record — that branch belongs to models whose `contact_field` is
    # optional, and pinning it against a model that forbids it only asserts the ORM's
    # required check.

    async def test_no_base_url_means_no_qr(self):
        doc = await self._document()
        await set_param("base_url", "")

        self.assertIsNone((await doc.report_portal_qr())["portal_url"])

    # -- the rendered report --------------------------------------------------

    async def _render_html(self, doc):
        report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
        await report.update(report_type="HTML")  # inspect HTML directly; rolled back
        content, _fn, _mt = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[doc.id]
        )
        return content.decode()

    async def test_the_rendered_invoice_carries_the_qr_image(self):
        """End to end: the data_method reaches the template, the template's guard passes,
        and `qr()` produces an embedded image. Each of those can fail silently on its own."""
        doc = await self._document()

        html = await self._render_html(doc)

        self.assertIn('data-anchor="inv_portal_qr"', html)
        self.assertIn("data:image/png;base64,", html)
        self.assertIn("View this invoice online", html)

    async def test_a_vendor_bill_renders_without_the_qr_block(self):
        """The template guard, not just the data_method: a bill must print clean."""
        bill = await self._document(doc_type="Vendor Bill")

        html = await self._render_html(bill)

        self.assertNotIn('data-anchor="inv_portal_qr"', html)
        self.assertNotIn("View this invoice online", html)
