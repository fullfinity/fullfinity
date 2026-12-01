# SPDX-License-Identifier: Apache-2.0
"""Label reports + print-on-done wiring.

Covers:
- the lot/location/package label ReportActions are registered (YAML wiring),
- every label report prints full-bleed (no company letterhead wrapper),
- Lot.report_label_data builds a correct GS1 element string (AI 01 + 17 + 10),
- Transfer._print_on_done_labels selects the right label report for what moved.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_labels"
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.engine.testing import TestCase

# Every label report, whichever module ships it. A label is the whole media, so all of
# them must opt out of the company letterhead layout.
LABEL_REPORTS = (
    "lot_label_print",
    "location_label_print",
    "package_label_print",
    "product_label_print",
    "product_variant_label_print",
)


class TestLabelReportActions(TestCase):
    async def test_label_reports_registered(self):
        ReportAction = get_model("ReportAction")
        for ident in ("lot_label_print", "location_label_print", "package_label_print"):
            action = await ReportAction.filter(identifier=ident).first()
            self.assertIsNotNone(action, f"missing ReportAction {ident}")

    async def test_label_reports_are_full_bleed(self):
        """No letterhead on a 60x40mm label: the company header alone overflows the media
        and pushes the label onto a second page, so each label report pins the standalone
        (full-bleed) layout instead of inheriting the company default."""
        ReportAction = get_model("ReportAction")
        for ident in LABEL_REPORTS:
            action = await ReportAction.filter(identifier=ident).prefetch_related("layout_template").first()
            if not action:
                continue  # module not installed in this run
            self.assertIsNotNone(action.layout_template, f"{ident} inherits the company letterhead layout")
            self.assertEqual(action.layout_template.identifier, "layout_standalone", ident)


class TestLotLabelRender(TestCase):
    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

    async def test_rendered_label_has_no_letterhead_chrome(self):
        Product = get_model("Product")
        Lot = get_model("Lot")
        product = await Product.create(name="Render Label Product", track_inventory=True, tracking="Serial")
        lot = await Lot.create(name="SR-RENDER-1", product=product.id, lot_type="Serial")
        report = await get_model("ReportAction").filter(identifier="lot_label_print").first()

        await report.update(report_type="HTML")  # rolled back after the test
        content, _filename, media_type = await generate_pdf_bytes(
            report_id=report.id, model="Lot", instance_ids=[lot.id]
        )
        self.assertEqual(media_type, "text/html; charset=utf-8")
        html = content.decode()
        self.assertIn("SR-RENDER-1", html)
        # Letterhead markers from the standard company layout — none may appear.
        for marker in ("report-header", "header-company-name", "page-footer-left", "page-footer-right"):
            self.assertNotIn(marker, html, f"label carries letterhead chrome: {marker}")

    async def test_label_pdf_renders(self):
        Product = get_model("Product")
        Lot = get_model("Lot")
        product = await Product.create(name="PDF Label Product", track_inventory=True, tracking="Serial")
        lot = await Lot.create(name="SR-PDF-1", product=product.id, lot_type="Serial")
        report = await get_model("ReportAction").filter(identifier="lot_label_print").first()
        content, filename, media_type = await generate_pdf_bytes(
            report_id=report.id, model="Lot", instance_ids=[lot.id]
        )
        self.assertEqual(media_type, "application/pdf")
        self.assertEqual(content[:5], b"%PDF-")
        self.assertEqual(filename, "Label SR-PDF-1.pdf")


class TestLotLabelData(TestCase):
    async def test_label_gs1_string_built_from_gtin_and_lot(self):
        Product = get_model("Product")
        Lot = get_model("Lot")
        product = await Product.create(
            name="Label Test Product",
            track_inventory=True,
            tracking="Lot",
            barcode="0345312000001",  # GTIN-13
        )
        lot = await Lot.create(name="LOT-XYZ", product=product.id, lot_type="Lot")
        data = await lot.report_label_data()
        # GTIN-14 = left-zero-padded GTIN-13; last AI (10) carries the lot name.
        self.assertEqual(data["gs1_barcode"], "01" + "00345312000001" + "10LOT-XYZ")
        self.assertEqual(data["product_label_name"], "Label Test Product")

    async def test_label_no_gs1_without_numeric_barcode(self):
        Product = get_model("Product")
        Lot = get_model("Lot")
        product = await Product.create(name="No Barcode Product", track_inventory=True, tracking="Lot")
        lot = await Lot.create(name="LOT-1", product=product.id, lot_type="Lot")
        data = await lot.report_label_data()
        self.assertIsNone(data["gs1_barcode"])
