# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fiscalization hooked onto the sale lifecycle.

A chain record is minted when a sale reaches Done — the moment it becomes a document that
existed. Not at quote (nothing happened yet) and not at print (a receipt can be reprinted),
and not before payment either, because `commit_on_print` finalizes before collecting and that
sale IS a real document from that instant.

The receipt blocks this contributes are deliberately generic: a document number and the chain
digest, which every regime shows in some form. A country module overrides `_receipt_blocks`
again to add what its authority prescribes — a QR, an ATCUD, a certificate number — and calls
`super()` to keep these.
"""
from fullfinity.engine.base import *


class PosSaleFiscal(Model):
    __inherit__ = "PosSale"

    fiscal_record = ManyToOne(
        "FiscalRecord",
        related_name="sales",
        on_delete="RESTRICT",
        description="Fiscal Record",
        hint="The chain entry minted when this sale was finalized.",
    )

    async def action_finalize(self):
        """Mint the chain record as the sale becomes Done.

        After `super()`, so a sale that fails to finalize never consumes a series number —
        gaplessness is the property being defended, and a burnt number is a hole.

        `mint` is idempotent per document and `action_finalize` is itself a no-op on a Done
        sale, so a retried or re-synced finalize appends nothing further.
        """
        already_done = self.state == "Done"
        result = await super().action_finalize()
        if already_done or self.state != "Done":
            return result

        record = await get_model("FiscalRecord").mint(
            self, document_type="Refund" if self.is_refund else "Sale",
            register_id=self.register_id,
        )
        if record:
            # Written with elevate() for the same reason the sale's own post-finalize writes
            # are: the cashier may not hold write access to a fiscal record, and must not.
            with elevate():
                await self.update(fiscal_record=record.id)
            await get_model("FiscalEvent").record(
                "Sale Refunded" if self.is_refund else "Sale Recorded",
                self.company_id,
                detail=record.document_number,
                register_id=self.register_id,
            )
        return result

    async def _receipt_blocks(self):
        """The document number and chain digest, which every regime surfaces in some form.

        Short digest, not the whole hash: a receipt is 42 characters wide, and the full value
        is on the record for an audit that needs it. A country module appends its own blocks
        on top of these.
        """
        blocks = await super()._receipt_blocks()
        await self.fetch_related("fiscal_record")
        record = self.fiscal_record
        if not record:
            return blocks
        blocks.append({
            "region": "pre_lines", "kind": "kv",
            "label": "Doc", "value": record.document_number,
        })
        blocks.append({
            "region": "post_totals", "kind": "kv",
            "label": "Chain", "value": (record.digest or "")[:16].upper(),
        })
        return blocks
