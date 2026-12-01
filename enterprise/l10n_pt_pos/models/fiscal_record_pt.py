# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The Portuguese signed chain — Ordinance 363/2010.

Overrides the three seams `pos_fiscal` exposes. The mechanism (gapless numbering, chaining,
the event registry, verification) is inherited; only what Portugal prescribes is restated
here.

**A caveat that belongs at the top, not in a footnote.** This module's verified primary source
is Ordinance 195/2020, whose specification I hold and whose worked example the QR composer
reproduces byte for byte (`test_pt_qr.py`). Ordinance 363/2010 — which defines the string that
is signed and the four characters taken from the signature — is NAMED by that specification
but not restated in it. The format below is the widely-published one and is isolated to a
single method so confirming it against the ordinance changes one function.

**Verify `_signed_string` and `hash_characters` against Ordinance 363/2010 before go-live.**
A wrong signature yields a QR that scans and then fails validation at AT, which is worse than
one that never scanned: nobody finds out until the audit.
"""
import base64

from fullfinity.engine.base import *


class FiscalRecordPT(Model):
    __inherit__ = "FiscalRecord"

    REGIME = "Portugal"

    async def _signed_string(cls, document, sequence_number, series, previous_signature):
        """What Ordinance 363/2010 signs.

        ``InvoiceDate;SystemEntryDate;InvoiceNo;GrossTotal;PreviousSignature`` — the document
        date, the moment it was entered, its full number, its gross total, and the previous
        document's signature, which is what makes the sequence a chain.

        See the module docstring: this format is not from a source I hold. One method, so one
        change confirms it.
        """
        issued = getattr(document, "created_date", None)
        date_part = issued.strftime("%Y-%m-%d") if issued else ""
        entry_part = issued.strftime("%Y-%m-%dT%H:%M:%S") if issued else ""
        number = f"{series.code}/{sequence_number}"
        gross = f"{float(getattr(document, 'total', 0) or 0):.2f}"
        return f"{date_part};{entry_part};{number};{gross};{previous_signature or ''}"

    async def _canonical_payload(cls, document, sequence_number, series):
        """Portugal hashes the ordinance's signed string, not the base's generic payload.

        Kept on the record verbatim so an audit can re-derive rather than trust — which is
        the same reason the base keeps its own.
        """
        if await cls._regime_code(document.company_id) != cls.REGIME:
            return await super()._canonical_payload(document, sequence_number, series)
        previous = await cls.last_for_series(series.id)
        return await cls._signed_string(
            document, sequence_number, series, previous.signature if previous else None
        )

    async def _sign(cls, canonical, previous_digest, digest, company_id):
        """RSA-SHA1 over the signed string, base64 — the producer's private key.

        Returns None when no key is configured, which leaves the record chained but unsigned.
        That is deliberate and visible: the receipt then omits the QR entirely rather than
        printing one whose Q field is invented, and `pos_sale_pt` says so on the slip.
        """
        key_pem = await get_model("Configuration").get_config(
            "l10n_pt_pos_private_key", company_id
        )
        if not key_pem:
            return None
        try:
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding

            key = serialization.load_pem_private_key(key_pem.encode("utf-8"), password=None)
            signature = key.sign(canonical.encode("utf-8"), padding.PKCS1v15(), hashes.SHA1())
        except Exception:
            # A misconfigured key must not take the till down mid-sale. The sale still
            # records and still chains; what it loses is the signature, and the receipt
            # reports that rather than printing a QR it cannot stand behind.
            from fullfinity.engine.logger import setup_logger

            setup_logger().error(
                "Portuguese fiscal signature failed — the sale is recorded and chained, but "
                "its receipt will print without a QR. Check the configured private key.",
                exc_info=True,
            )
            return None
        return base64.b64encode(signature).decode("ascii")
