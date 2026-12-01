# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The Portuguese QR payload, checked against the authority's OWN worked example.

Ordinance 195/2020's Technical Specifications v1.1 publishes a message for each document type
it covers. Section 5.2 is a simplified invoice — which is exactly what a POS receipt is — so
this suite asserts the composer reproduces that published string byte for byte.

That is the strongest grounding available for this module: it tests against the source rather
than against our reading of it. Everything else here (a signature format named but not
restated by the specification) is flagged in the code as needing verification.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_pt_pos -k pt_qr
"""

from fullfinity.engine.testing import TestCase

# ABSOLUTE: the runner loads a test file with no parent package, so a relative import raises
# at load time — and the run still reports OK, with only the exit code dissenting.
from fullfinity.enterprise.l10n_pt_pos.models import _qr

# Ordinance 195/2020, Technical Specifications v1.1, section 5.2 — "Example 2 – Simplified
# Invoice". Reproduced verbatim; do not reformat.
ORDINANCE_SIMPLIFIED_INVOICE = (
    "A:123456789*B:999999990*C:PT*D:FS*E:N*F:20190812*G:FS CDVF/12345"
    "*H:CDF7T5HD-12345*I1:PT*I7:0.65*I8:0.15*N:0.15*O:0.80*Q:YhGV*R:9999*S:NU;0.80"
)


class PortugueseQrTests(TestCase):
    def _simplified_invoice_fields(self):
        """The section 5.2 example, as the fields the composer takes."""
        fields = {
            "A": "123456789",
            "B": _qr.FINAL_CONSUMER_TIN,
            "C": "PT",
            "D": "FS",
            "E": "N",
            "F": "20190812",
            "G": "FS CDVF/12345",
            "H": "CDF7T5HD-12345",
            "N": _qr.money(0.15),
            "O": _qr.money(0.80),
            "Q": "YhGV",
            "R": "9999",
            "S": "NU;0.80",
        }
        fields.update(_qr.tax_region_fields([
            {"region": "PT", "standard_base": 0.65, "standard_tax": 0.15},
        ]))
        return fields

    def test_it_reproduces_the_ordinances_own_example(self):
        """The whole point of this suite. If this drifts, the code we print is not the code
        the authority specified."""
        self.assertEqual(_qr.compose(self._simplified_invoice_fields()),
                         ORDINANCE_SIMPLIFIED_INVOICE)

    def test_a_rate_the_document_did_not_use_is_omitted_not_zeroed(self):
        """"In the absence of information, the respective field should not be created."
        Writing I2:0.00 for an exempt base the sale never had is a different document."""
        message = _qr.compose(self._simplified_invoice_fields())
        for absent in ("I2:", "I3:", "I4:", "I5:", "I6:", "J1:", "K1:", "L:", "M:", "P:"):
            self.assertNotIn(absent, message, absent)

    def test_fields_appear_in_the_specified_order(self):
        """"always in the order indicated in the table" — a scanner validating against AT
        reads positionally, so order is not cosmetic."""
        message = _qr.compose(self._simplified_invoice_fields())
        codes = [part.split(":", 1)[0] for part in message.split("*")]
        self.assertEqual(codes, ["A", "B", "C", "D", "E", "F", "G", "H", "I1", "I7", "I8",
                                 "N", "O", "Q", "R", "S"])

    def test_money_is_always_two_places(self):
        """Euros, dot decimal, two places "regardless of the number of decimal places shown
        in the database"."""
        self.assertEqual(_qr.money(0.8), "0.80")
        self.assertEqual(_qr.money(1234.5678), "1234.57")
        self.assertEqual(_qr.money(0), "0.00")
        self.assertEqual(_qr.money(None), "0.00")

    def test_a_missing_mandatory_field_is_refused(self):
        """A QR that scans and then fails validation at AT is worse than one refused at the
        till, because nobody finds out until the audit."""
        fields = self._simplified_invoice_fields()
        del fields["H"]                       # ATCUD
        with self.assertRaises(ValueError):
            _qr.compose(fields)

    def test_an_over_length_value_is_refused(self):
        fields = self._simplified_invoice_fields()
        fields["A"] = "1234567890"            # issuer TIN is 9
        with self.assertRaises(ValueError):
            _qr.compose(fields)

    def test_field_s_may_not_carry_the_separator(self):
        """`*` inside a value would split the message into fields that do not exist."""
        fields = self._simplified_invoice_fields()
        fields["S"] = "NU*0.80"
        with self.assertRaises(ValueError):
            _qr.compose(fields)

    def test_up_to_three_tax_regions_map_to_I_J_K(self):
        """Mainland, Azores and Madeira on one document — the case the J and K groups exist
        for."""
        mapped = _qr.tax_region_fields([
            {"region": "PT", "standard_base": 10, "standard_tax": 2.3},
            {"region": "PT-AC", "standard_base": 20, "standard_tax": 3.2},
            {"region": "PT-MA", "standard_base": 30, "standard_tax": 4.5},
        ])
        self.assertEqual(mapped["I1"], "PT")
        self.assertEqual(mapped["J1"], "PT-AC")
        self.assertEqual(mapped["K1"], "PT-MA")
        self.assertEqual(mapped["K8"], "4.50")

    def test_a_fourth_tax_region_is_refused(self):
        """The specification allows three "simultaneously"; a fourth has nowhere to go and
        would be silently dropped."""
        with self.assertRaises(ValueError):
            _qr.tax_region_fields([{"region": r} for r in ("PT", "PT-AC", "PT-MA", "ES")])

    def test_a_region_with_no_rate_declares_zero(self):
        """"in the case of a document issued without an indication of the VAT rate ... fill in
        with «0»" — I1:0, not an absent I1, which is mandatory."""
        self.assertEqual(_qr.tax_region_fields([{}])["I1"], "0")

    def test_the_hash_characters_are_positions_1_11_21_and_31(self):
        signature = "".join(str(i % 10) for i in range(1, 61))   # 1234567890123456...
        self.assertEqual(_qr.hash_characters(signature), "1111")
        letters = "abcdefghij" * 6
        self.assertEqual(_qr.hash_characters(letters), "aaaa")

    def test_a_signature_too_short_to_sample_is_refused(self):
        """Rather than pad or truncate into a Q that looks plausible."""
        with self.assertRaises(ValueError):
            _qr.hash_characters("short")
