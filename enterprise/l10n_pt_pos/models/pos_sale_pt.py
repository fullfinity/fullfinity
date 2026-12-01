# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What a Portuguese receipt carries — ATCUD, the QR, and the certified-software legend."""
from fullfinity.engine.base import *

from ._qr import FINAL_CONSUMER_TIN, compose, hash_characters, money, tax_region_fields


class PosSalePortuguese(Model):
    __inherit__ = "PosSale"

    REGIME = "Portugal"

    # A POS receipt is a FATURA SIMPLIFICADA; a refund is a credit note. SAF-T InvoiceType.
    _DOCUMENT_TYPE = {"sale": "FS", "refund": "NC"}

    async def _pt_tax_regions(self):
        """The document's VAT, grouped the way the QR's I/J/K blocks want it.

        Base rates only — a document spanning mainland, Azores and Madeira would fill J and K,
        which `tax_region_fields` supports; resolving WHICH region a line belongs to needs the
        tax's own region, and is left until a real multi-region install asks for it rather
        than guessed at now.
        """
        await self.fetch_related("lines", "lines__taxes")
        standard_base = float(self.subtotal)
        standard_tax = float(self.tax_total)
        return [{"region": "PT", "standard_base": standard_base, "standard_tax": standard_tax}]

    async def _pt_qr_message(self, record):
        """The QR message for this sale, or None when it cannot be composed honestly.

        Returns None — rather than a partial code — when the certificate number or the
        signature is missing. Both are mandatory fields; inventing either produces a code
        that scans and then fails validation at AT, and nobody discovers that until an audit.
        """
        await self.fetch_related("company", "customer")
        company = self.company
        certificate = await get_model("Configuration").get_config(
            "l10n_pt_pos_certificate_number", self.company_id
        )
        if not certificate or not record.signature:
            return None

        customer = self.customer
        issued = record.issued_at
        fields = {
            "A": (company.tax_number or "").replace(" ", "") if company else "",
            # A sale to someone who gave no tax number is issued to "Consumidor final",
            # which the specification names as this exact value.
            "B": (customer.tax_number or "").replace(" ", "") if customer and customer.tax_number
            else FINAL_CONSUMER_TIN,
            "C": "PT",
            "D": self._DOCUMENT_TYPE["refund" if self.is_refund else "sale"],
            "E": "N",                                   # SAF-T InvoiceStatus: normal
            "F": issued.strftime("%Y%m%d") if issued else "",
            "G": record.document_number,
            "H": await self._pt_atcud(record),
            "N": money(self.tax_total),
            "O": money(self.total),
            "Q": hash_characters(record.signature),
            "R": str(certificate),
        }
        fields.update(tax_region_fields(await self._pt_tax_regions()))
        return compose(fields)

    async def _pt_atcud(self, record):
        """``<series validation code>-<sequential>``.

        The validation code is issued per SERIES by the authority's e-Séries service, in
        advance — which is what lets a Portuguese till keep selling offline: register the
        series once, mint documents without asking anyone.

        A series with no code yet yields ``0-<n>``, the documented placeholder for a series
        that has not been communicated. It is not a substitute for registering one.
        """
        await record.fetch_related("series")
        code = (record.series.validation_code or "").strip() if record.series else ""
        return f"{code or '0'}-{record.sequence_number}"

    async def _receipt_blocks(self):
        """ATCUD above the lines, the QR at the foot, the legend beneath it.

        Calls `super()` first, so the document number and chain digest `pos_fiscal`
        contributes stay — this appends what Portugal prescribes on top.
        """
        blocks = await super()._receipt_blocks()
        if await get_model("Configuration").get_config("fiscal_regime", self.company_id) != self.REGIME:
            return blocks

        await self.fetch_related("fiscal_record")
        record = self.fiscal_record
        if not record:
            return blocks

        blocks.append({
            "region": "pre_lines", "kind": "kv",
            "label": "ATCUD", "value": await self._pt_atcud(record),
        })

        certificate = await get_model("Configuration").get_config(
            "l10n_pt_pos_certificate_number", self.company_id
        )
        message = await self._pt_qr_message(record)
        if not message:
            blocks.append(_qr_unavailable(t("check the certificate number and signing key")))
            return blocks

        from fullfinity.modules.pos.models._receipt_blocks import build_qr_block

        # 30 mm and ECC "M" are the ordinance's own symbol parameters, not a house style.
        qr_block = build_qr_block(
            message, min_mm=30, error="m",
            caption=t("Processado por programa certificado n.º {number}/AT", number=certificate),
        )
        # The QR could be composed but not drawn (an encoder refusal, a payload too large for
        # the roll). That used to print a receipt with no QR and nothing on it saying so —
        # the case below the missing-certificate one, and just as non-compliant.
        blocks.append(qr_block or _qr_unavailable(t("the code could not be printed")))
        return blocks


def _qr_unavailable(reason):
    """The slip's own notice that its fiscal QR is missing. A Portuguese receipt without the QR
    is not compliant, and a cashier who can see that can escalate it; one that silently omits
    it cannot. One wording, whatever the cause."""
    return {
        "region": "footer", "kind": "text", "align": "center",
        "text": t("Fiscal QR unavailable — {reason}", reason=reason),
    }
