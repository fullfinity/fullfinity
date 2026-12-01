# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A Portuguese sale, end to end — the seam carrying a real regime.

`test_pt_qr.py` proves the composer matches the ordinance. This proves the rest of the path:
a sale finalizes, the chain signs it, and the ATCUD and QR reach the receipt through the block
vocabulary without the register knowing what either means.

It is also the first real consumer of that vocabulary. Until now the only evidence it was
usable was a fixture we wrote ourselves.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_pt_pos -k pt_receipt
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# ABSOLUTE: the runner loads a test file with no parent package, so a relative import raises
# at load time — and the run still reports OK, with only the exit code dissenting.
from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


def _test_key_pem():
    """A throwaway RSA key. 1024-bit because that is what the ordinance's signature format
    uses — this is a fixture, not a recommendation."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


class PortugueseReceiptTests(PosTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.Series = get_model("FiscalSeries")
        cls.Config = get_model("CompanyConfig")

    async def _portugal(self, certificate="9999", with_key=True):
        await self.Config.set_value("fiscal_regime", "Portugal", company_id=self.company.id)
        await self.Config.set_value(
            "l10n_pt_pos_certificate_number", certificate, company_id=self.company.id
        )
        if with_key:
            await self.Config.set_value(
                "l10n_pt_pos_private_key", _test_key_pem(), company_id=self.company.id
            )
        await self.company.update(tax_number="123456789")
        return (await self.Series.create(
            name="Faturas Simplificadas", code="FS 2026", document_type="Sale",
            validation_code="CDF7T5HD", company=self.company.id,
        ))[0]

    async def _sell(self):
        _, variant = await self._make_product(50.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        return await self.PosSale.checkout(
            register.id, session["id"],
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 50.0}],
            sale_uuid=f"pt-{uuid.uuid4().hex[:8]}",
        )

    def _blocks(self, receipt, region=None, kind=None):
        return [
            b for b in receipt["blocks"]
            if (region is None or b.get("region") == region) and (kind is None or b.get("kind") == kind)
        ]

    async def test_the_atcud_reaches_the_receipt(self):
        """`<series validation code>-<sequential>`. Issued per series in advance, which is
        what lets a Portuguese till keep selling offline."""
        await self._portugal()
        receipt = await self._sell()
        atcud = [b for b in receipt["blocks"] if b.get("label") == "ATCUD"]
        self.assertTrue(atcud, "no ATCUD on a Portuguese receipt")
        self.assertEqual(atcud[0]["value"], "CDF7T5HD-1")

    async def test_the_qr_reaches_the_receipt_as_a_rasterized_symbol(self):
        await self._portugal()
        receipt = await self._sell()
        qrs = self._blocks(receipt, region="footer", kind="qr")
        self.assertTrue(qrs, "no fiscal QR on a Portuguese receipt")
        block = qrs[0]
        self.assertEqual(block["min_mm"], 30)          # the ordinance's own dimension
        self.assertTrue(block["raster"]["data"])       # printable with the cable unplugged
        self.assertTrue(block["data_uri"].startswith("data:image/png;base64,"))
        self.assertIn("programa certificado", block["caption"])

    async def test_the_qr_payload_is_the_ordinances_shape(self):
        """Composed by the same function `test_pt_qr` pins to the published example — this
        checks the SALE feeds it the right values."""
        await self._portugal()
        receipt = await self._sell()
        message = self._blocks(receipt, region="footer", kind="qr")[0]["data"]
        self.assertTrue(message.startswith("A:123456789*B:999999990*C:PT*D:FS*E:N*F:"))
        self.assertIn("*H:CDF7T5HD-1*", message)
        self.assertIn("*R:9999", message)
        self.assertIn("*O:", message)                  # gross total is mandatory
        parts = dict(p.split(":", 1) for p in message.split("*") if ":" in p)
        self.assertEqual(len(parts["Q"]), 4)           # four characters from the hash

    async def test_a_sale_is_signed_and_chained(self):
        await self._portugal()
        await self._sell()
        await self._sell()
        Record = get_model("FiscalRecord")
        records = await Record.filter(company=self.company.id).order_by("id ASC").all()
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertTrue(record.signature, "a Portuguese record must be signed")
        # The ordinance's chain: each signed string ends with the PREVIOUS signature.
        self.assertTrue(records[1].canonical.endswith(records[0].signature))

    async def test_without_a_certificate_number_the_receipt_says_so(self):
        """Field R is mandatory. Printing a QR without it would scan and then fail validation
        at AT — so the slip reports the problem instead, where a cashier can escalate it."""
        await self._portugal(certificate="")
        receipt = await self._sell()
        self.assertEqual(self._blocks(receipt, region="footer", kind="qr"), [])
        texts = " ".join(b.get("text", "") for b in self._blocks(receipt, kind="text"))
        self.assertIn("QR unavailable", texts)

    async def test_a_qr_that_cannot_be_drawn_is_announced_on_the_slip(self):
        """The QR could be composed but not drawn (an encoder refusal, a payload too large for
        the roll). The receipt used to print with no QR and nothing saying so — as
        non-compliant as the missing-certificate case above, and silent where that one is not."""
        from unittest.mock import patch

        await self._portugal()
        with patch("fullfinity.modules.pos.models._receipt_blocks.build_qr_block",
                   lambda *a, **k: None):
            receipt = await self._sell()
        self.assertEqual(self._blocks(receipt, region="footer", kind="qr"), [])
        texts = " ".join(b.get("text", "") for b in self._blocks(receipt, kind="text"))
        self.assertIn("QR unavailable", texts, "a receipt missing its fiscal QR says nothing")

    async def test_without_a_signing_key_the_sale_still_records(self):
        """A misconfigured key must not take the till down. The sale records and chains; what
        it loses is the signature, and the receipt reports that."""
        await self._portugal(with_key=False)
        receipt = await self._sell()
        self.assertEqual(receipt["state"], "Done")
        self.assertEqual(self._blocks(receipt, region="footer", kind="qr"), [])

    async def test_another_company_is_untouched(self):
        """The regime is company-scoped. A company that never opted in must see none of this
        — the module is installed for the group, not for one country's subsidiary."""
        receipt = await self._sell()
        self.assertEqual(self._blocks(receipt, kind="qr"), [])
        self.assertEqual([b for b in receipt["blocks"] if b.get("label") == "ATCUD"], [])
