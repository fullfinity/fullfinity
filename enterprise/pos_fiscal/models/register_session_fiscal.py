# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fiscalization hooked onto the session lifecycle — the Z report as a fiscal document.

The daily closure is the artifact an inspector asks for alongside the receipts, so under a
fiscal regime it is not merely a printout: it gets its own series, its own number, and its own
link in the chain. Opening and closing are also the events a regime's registry expects.
"""
from fullfinity.engine.base import *


class RegisterSessionFiscal(Model):
    __inherit__ = "RegisterSession"

    fiscal_record = ManyToOne(
        "FiscalRecord",
        related_name="sessions",
        on_delete="RESTRICT",
        description="Fiscal Record",
        hint="The chain entry minted when this session was closed (the Z report).",
    )

    async def action_open(self, opening_float=0.0, cashier=None):
        result = await super().action_open(opening_float=opening_float, cashier=cashier)
        await get_model("FiscalEvent").record(
            "Session Opened", self.company_id, detail=self.name, register_id=self.register_id
        )
        return result

    async def action_close(self, counted_cash=0.0):
        """Close, then mint the Z record.

        After `super()`, so a close that fails never consumes a series number. Minting reads
        the session's own totals, which are only final once it has closed.
        """
        already_closed = self.state == "Closed"
        result = await super().action_close(counted_cash=counted_cash)
        if already_closed or self.state != "Closed":
            return result

        record = await get_model("FiscalRecord").mint(
            self, document_type="Session Report", register_id=self.register_id
        )
        if record:
            with elevate():
                await self.update(fiscal_record=record.id)
        await get_model("FiscalEvent").record(
            "Session Closed", self.company_id,
            detail=(record.document_number if record else self.name),
            register_id=self.register_id,
        )
        return result

    async def _report_blocks(self):
        """The Z report's own number and chain digest.

        A country module appends what its authority prescribes — a signed QR, a period
        declaration — and calls `super()` to keep these.
        """
        blocks = await super()._report_blocks()
        await self.fetch_related("fiscal_record")
        record = self.fiscal_record
        if not record:
            return blocks
        blocks.append({
            "region": "header", "kind": "kv",
            "label": "Document", "value": record.document_number,
        })
        blocks.append({
            "region": "footer", "kind": "kv",
            "label": "Chain", "value": (record.digest or "")[:16].upper(),
        })
        return blocks
