"""GS1 mechanics unit tests (pure tokenizer — no typing, no database).

AI -> type mapping is rule-driven and tested at the model level
(see test_barcode_resolve.py); here we only verify standard tokenization.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.modules.barcode.services.gs1 import tokenize_gs1, looks_gs1, FNC1


class TestGs1Tokenizer(TestCase):
    def _by_ai(self, tokens):
        return {t["ai"]: t for t in tokens}

    async def test_single_datamatrix_gtin_lot_serial_qty(self):
        """One DataMatrix -> four raw AI/value segments (no types here)."""
        s = "0109501101020917" + "10ABC123" + FNC1 + "21SN999" + FNC1 + "3012"
        tokens = self._by_ai(tokenize_gs1(s))
        self.assertEqual(tokens["01"]["value"], "09501101020917")
        self.assertEqual(tokens["10"]["value"], "ABC123")
        self.assertEqual(tokens["21"]["value"], "SN999")
        self.assertEqual(tokens["30"]["value"], "12")

    async def test_fixed_length_ai_needs_no_separator(self):
        tokens = self._by_ai(tokenize_gs1("0109501101020917" + "21SN1"))
        self.assertEqual(tokens["01"]["value"], "09501101020917")
        self.assertEqual(tokens["21"]["value"], "SN1")

    async def test_variable_length_ai_terminated_by_fnc1(self):
        tokens = self._by_ai(tokenize_gs1("10LOT-WITH-DASHES" + FNC1 + "21S1"))
        self.assertEqual(tokens["10"]["value"], "LOT-WITH-DASHES")
        self.assertEqual(tokens["21"]["value"], "S1")

    async def test_weight_decimal_family(self):
        """AI 3103 applies 3 implied decimals to a 6-digit value (standard mechanics)."""
        tokens = tokenize_gs1("3103001250")
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]["ai"], "3103")
        self.assertEqual(tokens[0]["value"], 1.250)

    async def test_symbology_identifier_stripped(self):
        tokens = self._by_ai(tokenize_gs1("]d20109501101020917" + "21SN42"))
        self.assertIn("01", tokens)
        self.assertEqual(tokens["21"]["value"], "SN42")

    async def test_sscc(self):
        tokens = tokenize_gs1("00123456789012345678")
        self.assertEqual(tokens[0]["ai"], "00")
        self.assertEqual(tokens[0]["value"], "123456789012345678")

    async def test_unknown_ai_stops_parsing(self):
        self.assertEqual(tokenize_gs1("99XYZ"), [])

    async def test_empty_input(self):
        self.assertEqual(tokenize_gs1(""), [])
        self.assertEqual(tokenize_gs1(None), [])

    async def test_looks_gs1_heuristic(self):
        self.assertTrue(looks_gs1("0109501101020917" + "21S1"))
        self.assertTrue(looks_gs1("10ABC" + FNC1 + "21S1"))
        self.assertTrue(looks_gs1("]d20109501101020917"))
        self.assertFalse(looks_gs1("5011010209171"))
        self.assertFalse(looks_gs1(""))
