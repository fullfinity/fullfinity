# SPDX-License-Identifier: Apache-2.0
"""Symbol renderer unit tests — Data Matrix (incl. GS1) and ZPL encoding.

These primitives live in the engine (``jinja_filters``) so every tier can reuse them;
the barcode module owns their tests because it is the symbology layer.
"""

import base64

from fullfinity.engine.jinja_filters import datamatrix_data_uri, zpl_barcode, zpl_label
from fullfinity.engine.testing import TestCase

FNC1 = "\x1d"


def _decode_svg(data_uri):
    assert data_uri.startswith("data:image/svg+xml;base64,")
    return base64.b64decode(data_uri.split(",", 1)[1]).decode()


class TestDataMatrixRenderer(TestCase):
    async def test_plain_datamatrix_svg(self):
        svg = _decode_svg(datamatrix_data_uri("ASSET-00042"))
        self.assertIn("<svg", svg)
        self.assertIn("<rect", svg)

    async def test_gs1_datamatrix_renders(self):
        # GTIN + lot as a GS1 element string; renderer adds the leading FNC1.
        value = "010345312000001117191125" + FNC1 + "10ABCD"
        svg = _decode_svg(datamatrix_data_uri(value, gs1=True))
        self.assertIn("<svg", svg)
        self.assertGreater(svg.count("<rect"), 1)

    async def test_empty_value_is_empty_string(self):
        self.assertEqual(datamatrix_data_uri(""), "")
        self.assertEqual(datamatrix_data_uri(None), "")


class TestZplEncoder(TestCase):
    async def test_code128_field(self):
        self.assertEqual(zpl_barcode("LOT-42", "code128"), "^FO20,20^BCN,100,N,N,N^FDLOT-42^FS")

    async def test_gs1_128_fnc1_token(self):
        z = zpl_barcode("0103453120000011" + FNC1 + "10ABCD", "gs1-128", gs1=True)
        self.assertIn(">8", z)  # ZPL FNC1 token, leading + at each separator
        self.assertTrue(z.startswith("^FO"))

    async def test_unknown_kind_raises(self):
        from fullfinity.engine.exceptions import ConfigurationError

        with self.assertRaises(ConfigurationError):
            zpl_barcode("X", "no-such-symbology")

    async def test_label_wraps_fields(self):
        label = zpl_label(zpl_barcode("A", "code128"), zpl_barcode("B", "datamatrix"))
        self.assertTrue(label.startswith("^XA"))
        self.assertTrue(label.endswith("^XZ"))
        self.assertIn("^BC", label)
        self.assertIn("^BX", label)

    async def test_empty_value_is_empty(self):
        self.assertEqual(zpl_barcode("", "code128"), "")
