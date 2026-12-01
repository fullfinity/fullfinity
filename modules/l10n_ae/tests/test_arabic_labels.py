# SPDX-License-Identifier: Apache-2.0
"""UAE invoices carry their labels in Arabic beside English, as the pack ships them.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ae -k test_arabic_labels
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ArabicLabelsTest(TestCase):
    async def test_the_shipped_regime_prints_arabic(self):
        regime = await get_model("InvoiceRegime").filter(identifier="ae_invoice_regime").prefetch_related(
            "second_language"
        ).first()
        self.assertEqual(regime.second_language.code, "ar")
        # Installing the pack enabled it, so its translations exist to print.
        self.assertTrue(regime.second_language.active)
        self.assertEqual(regime.translated("invoice_title", "ar"), "فاتورة ضريبية")
        self.assertEqual(regime.translated("credit_note_title", "ar"), "إشعار دائن ضريبي")
