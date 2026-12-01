# SPDX-License-Identifier: Apache-2.0
"""The receipt-block slot contract, Python side.

A receipt renders in FOUR places — thermal ops, browser-print HTML, the on-screen slip, and
the emailed copy — and they must agree: a printed receipt that disagrees with its stored or
emailed twin is itself the compliance failure under every fiscal regime we target. Three of
those renderers are JS (``app/src/components/PosRegister/receiptBlocks.jsx``, pinned by
``receiptBlocks.test.jsx``); the fourth is here. Both suites read the SAME
``receiptBlocks.fixture.json``, so a seventh block kind that lands in one implementation
fails the other.

Run with:
    ./fullfinity-server -c config.yaml test --module pos -k receipt_blocks
"""

import json

from pathlib import Path

from fullfinity.engine.testing import TestCase



def _rb():
    """The helper under test, imported LAZILY — never at module scope.

    Importing `fullfinity.modules.pos.models._receipt_blocks` pulls in its PARENT package,
    which runs `models/__init__.py` and defines every pos model class. At module scope that
    happens during test COLLECTION, before the loader has set a current module — and model
    registration is gated on that context, so the classes register nowhere. The loader's
    later import is then a `sys.modules` no-op, so they stay unregistered and every model
    lookup in the run fails, in whichever module happens to ask first. It reads as an
    unrelated module being broken.

    Inside a test the package is already imported correctly, so this is a cheap no-op.
    """
    from fullfinity.modules.pos.models import _receipt_blocks

    return _receipt_blocks


# The single shared contract. It lives beside the JS adapters because that is where the
# majority of the renderers are; this suite reaches across to the same file on purpose —
# two copies of a fixture is two contracts.
_FIXTURE = (
    Path(__file__).resolve().parents[4]
    / "app" / "src" / "components" / "PosRegister" / "receiptBlocks.fixture.json"
)


_DATA = json.loads(_FIXTURE.read_text(encoding="utf-8"))
BLOCKS = _DATA["blocks"]
REJECTED = _DATA["rejected"]
SESSION_BLOCKS = _DATA["session_blocks"]
SESSION_REJECTED = _DATA["session_rejected"]


class ReceiptBlockVocabularyTests(TestCase):
    """The vocabulary itself — pure functions, no database."""

    def test_fixture_is_shared_with_the_js_adapters(self):
        """If this path ever breaks, the two implementations are no longer pinned together."""
        self.assertTrue(_FIXTURE.exists(), f"shared fixture missing at {_FIXTURE}")

    def test_fixture_exercises_every_kind_and_every_region(self):
        """A block kind with no fixture coverage is a kind whose two renderers can silently
        disagree — so the fixture is required to cover all of them."""
        self.assertEqual({b["kind"] for b in BLOCKS}, set(_rb().KINDS))
        self.assertEqual({b["region"] for b in BLOCKS}, set(_rb().REGIONS))

    def test_blocks_in_selects_one_region_in_declaration_order(self):
        self.assertEqual(
            [b["label"] for b in _rb().blocks_in(BLOCKS, "pre_lines")],
            ["ATCUD", "Certificado"],
        )

    def test_blocks_in_drops_malformed_blocks(self):
        """An unknown region or kind is DROPPED, never rendered somewhere arbitrary — a fiscal
        element in the wrong place on a receipt is worse than one that is absent."""
        for region in _rb().REGIONS:
            self.assertEqual(_rb().blocks_in(REJECTED, region), [])

    def test_blocks_in_tolerates_a_missing_list(self):
        for value in (None, "nope", 7, {}):
            self.assertEqual(_rb().blocks_in(value, "footer"), [])


class ReceiptBlockHtmlTests(TestCase):
    """The email renderer, asserted against the same fixture as its JS twin."""

    def test_empty_region_renders_nothing(self):
        """Every install without a localization module — the emailed receipt must be
        byte-identical to what it was before this seam existed."""
        for value in ([], None):
            for region in _rb().REGIONS:
                self.assertEqual(_rb().render_blocks_html(value, region), "")

    def test_contiguous_kv_blocks_share_one_table(self):
        """So their values line up in a single column, the way Subtotal/Tax/Total already do."""
        html = _rb().render_blocks_html(BLOCKS, "pre_lines")
        self.assertEqual(html.count("<table"), 1)
        self.assertIn(">ATCUD<", html)
        self.assertIn(">JFCT3-142<", html)

    def test_qr_is_sized_in_real_millimetres(self):
        """Portugal mandates a QR of at least 30x30 mm (Ordinance 195/2020) and Spain 30-40 mm.
        A pixel-relative size would silently produce an illegal symbol."""
        html = _rb().render_blocks_html(BLOCKS, "footer")
        self.assertIn("width:30mm;height:30mm", html)
        # A barcode keeps its aspect ratio rather than being forced square.
        self.assertIn("width:25mm;height:auto", _rb().render_blocks_html(BLOCKS, "post_totals"))

    def test_qr_payload_never_reaches_the_reader_as_text(self):
        """`data` is opaque — Portugal's `*`-delimited field string and Spain's AEAT URL are
        rendered as a symbol, not printed."""
        html = _rb().render_blocks_html(BLOCKS, "footer")
        self.assertNotIn("agenciatributaria", html)
        self.assertNotIn("*H:JFCT3-142*", html)

    def test_graphical_blocks_carry_alt_text(self):
        """The image IS the content of a QR; a bare alt="" hides it from a screen reader."""
        html = _rb().render_blocks_html(BLOCKS, "footer")
        self.assertIn("alt='Processado por programa certificado n.º 3142/AT'", html)
        self.assertIn("alt='Selo'", html)

    def test_block_content_is_escaped(self):
        html = _rb().render_blocks_html(
            [{"region": "footer", "kind": "text", "text": "<script>x</script>"}], "footer"
        )
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_newline_in_a_text_block_becomes_a_line_break(self):
        self.assertIn(
            "IVA - regime de caixa<br/>Art. 18.º CIVA",
            _rb().render_blocks_html(BLOCKS, "post_lines"),
        )


class ReceiptSymbolTests(TestCase):
    """Symbol rasterization. The register cannot do this: bit-packing belongs on the server,
    and the payload comes from a signature chain that only exists here."""

    def test_qr_carries_both_a_thermal_raster_and_a_png(self):
        """A receipt must print with the cable unplugged, so a graphical block can never
        carry a URL — the bytes ride in the payload, exactly as the logo already does."""
        # A real Portuguese payload (Ordinance 195/2020 field order).
        payload = (
            "A:123456789*B:999999990*C:PT*D:FT*E:N*F:20260519*G:FT 2026/142"
            "*H:JFCT3-142*I1:PT*I7:200.00*I8:46.00*N:46.00*O:246.00*Q:X9aB*R:3142"
        )
        block = _rb().build_qr_block(payload, caption="Processado por programa certificado")
        self.assertIsNotNone(block)
        self.assertEqual(block["kind"], "qr")
        self.assertEqual(block["region"], "footer")
        self.assertEqual(block["data"], payload)
        self.assertTrue(block["data_uri"].startswith("data:image/png;base64,"))
        self.assertTrue(block["raster"]["data"])

    def test_qr_raster_is_wide_enough_for_the_regulated_size(self):
        """30 mm at the 203 dpi thermal pitch is ~240 dots. A symbol below the mandated
        physical size is not a legal receipt, and neither the printer nor the register can
        measure millimetres — so the server sizes it."""
        block = _rb().build_qr_block("X" * 40, min_mm=30)
        self.assertGreaterEqual(block["raster"]["width"], 240)
        self.assertEqual(block["min_mm"], 30)

    def test_qr_raster_never_exceeds_the_narrow_roll(self):
        """58 mm paper is ~384 printable dots; a wider symbol is clipped, and a clipped QR
        prints without complaint and never scans."""
        block = _rb().build_qr_block("Y" * 400, min_mm=60)
        self.assertLessEqual(block["raster"]["width"], 384)

    def test_qr_raster_is_byte_aligned_per_row(self):
        """The packing the ESC/POS <image> element expects: MSB-first, rows padded to a byte
        boundary. Shared with the logo so there is exactly one implementation."""
        import base64

        block = _rb().build_qr_block("alignment", min_mm=30)
        raster = block["raster"]
        expected = ((raster["width"] + 7) // 8) * raster["height"]
        self.assertEqual(len(base64.b64decode(raster["data"])), expected)

    def test_barcode_renders_and_stays_within_the_roll(self):
        block = _rb().build_barcode_block("FT2026142", symbology="Code128", caption="FT 2026/142")
        self.assertIsNotNone(block)
        self.assertEqual(block["symbology"], "Code128")
        self.assertLessEqual(block["raster"]["width"], 384)
        self.assertTrue(block["data_uri"].startswith("data:image/png;base64,"))

    def test_unencodable_payload_degrades_instead_of_raising(self):
        """A receipt is not the place to raise. An EAN13 needs 12-13 digits; a caller that
        hands it a sale reference gets None and falls back to a text block."""
        self.assertIsNone(_rb().build_barcode_block("not-an-ean", symbology="EAN13"))
        self.assertIsNone(_rb().build_barcode_block("123", symbology="Interleaved2of5"))


# The base seam contributing no blocks is asserted on a REAL sale, in
# `test_pos_cash_sale.py::test_pos_ui_flow` (`receipt["blocks"] == []`). It used to be
# asserted here on a bare `PosSale()`, which passed while pos was the only module composing
# `_receipt_blocks` and broke the moment a localization joined the chain: a directly
# constructed instance is not a cursor over a page, so the first override that calls
# `fetch_related` raises. The scenario was never real — these methods only ever run on a
# persisted document.


class SessionReportBlockTests(TestCase):
    """The X/Z session report — the SECOND document a country module has to reach.

    The Z report is the daily closure artifact: several fiscal regimes prescribe its content,
    give it its own sequence and require it retained. A module that could sign every receipt
    and not reach this document would still be incomplete.

    It has its own regions, because it is a different document: counts and breakdowns, no
    lines. The block KINDS are shared — that is the part worth sharing.
    """

    async def test_session_regions_are_not_receipt_regions(self):
        """`pre_lines` on a document with no lines can never be right, and a country module
        aiming a fiscal counter there would render nothing, silently."""
        rb = _rb()
        self.assertNotIn("pre_lines", rb.SESSION_REGIONS)
        self.assertNotIn("post_lines", rb.SESSION_REGIONS)
        for region in rb.SESSION_REGIONS:
            self.assertEqual(
                rb.blocks_in(SESSION_REJECTED, region, rb.SESSION_REGIONS), []
            )

    async def test_the_kinds_are_shared_with_the_receipt(self):
        rb = _rb()
        for block in SESSION_BLOCKS:
            self.assertIn(block["kind"], rb.KINDS, block["kind"])

    async def test_each_session_region_renders(self):
        rb = _rb()
        blocks = SESSION_BLOCKS
        self.assertIn("RELATÓRIO DE FECHO", rb.render_blocks_html(blocks, "header", rb.SESSION_REGIONS))
        self.assertIn("Documentos emitidos", rb.render_blocks_html(blocks, "post_counts", rb.SESSION_REGIONS))
        self.assertIn("FT 2026", rb.render_blocks_html(blocks, "post_totals", rb.SESSION_REGIONS))
        self.assertIn("<hr/>", rb.render_blocks_html(blocks, "post_tenders", rb.SESSION_REGIONS))

    async def test_a_fiscal_qr_reaches_the_z_report_at_its_regulated_size(self):
        rb = _rb()
        html = rb.render_blocks_html(SESSION_BLOCKS, "footer", rb.SESSION_REGIONS)
        self.assertIn("width:30mm;height:30mm", html)
        self.assertIn("Processado por programa certificado", html)
        self.assertNotIn("*H:JFCT3-7*", html)     # the payload stays opaque

    async def test_an_empty_session_report_renders_nothing(self):
        rb = _rb()
        for region in rb.SESSION_REGIONS:
            self.assertEqual(rb.render_blocks_html([], region, rb.SESSION_REGIONS), "")
            self.assertEqual(rb.render_blocks_html(None, region, rb.SESSION_REGIONS), "")
