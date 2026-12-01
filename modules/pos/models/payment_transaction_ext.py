# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PosPaymentTransaction(Model):
    """POS-specific booking hooks on `PaymentTransaction`.

    A POS card/QR payment carries `document_model == "PosSale"`. Two overrides
    keep the accounting correct:

    - `_create_payment_record` is **skipped** for POS — a register sale is booked
      by the shift close (`RegisterSession.action_close` posts one balanced
      summary entry that debits each tender's journal). Creating a per-transaction
      `Payment` here would double-count the card/QR receipt.
    - `_on_payment_success` creates the `PosTender` for the sale (idempotently),
      so the *same* path serves both the synchronous terminal capture and the
      asynchronous QR webhook confirm.

    The tender split (base amount vs. tip) and the target tender type are stashed
    on `pending_action_data` by the `PosSale.collect_*` orchestrators.
    """

    __inherit__ = "PaymentTransaction"

    async def _create_payment_record(self):
        # POS reconciles through the session-close GL entry, not a per-transaction
        # Payment — see RegisterSession.action_close.
        if self.document_model == "PosSale":
            return
        return await super()._create_payment_record()

    async def _on_payment_success(self):
        if self.document_model == "PosSale" and self.document_id:
            await self._pos_create_tender()
            return
        return await super()._on_payment_success()

    async def _pos_create_tender(self):
        """Create the PosTender linked to this captured transaction. Idempotent:
        one tender per transaction, so a retried capture or a duplicate webhook
        never books twice."""
        PosSale = get_model("PosSale")
        PosTender = get_model("PosTender")

        sale = await PosSale.filter(id=self.document_id).first()
        if not sale:
            return
        if await PosTender.filter(transaction=self.id).exists():
            return

        data = self.pending_action_data or {}
        tender_type_id = data.get("pos_tender_type_id")
        if not tender_type_id:
            return
        base_amount = data.get("pos_amount")
        if base_amount is None:
            base_amount = float(self.amount)
        await PosTender.create(
            sale=sale.id,
            tender_type=tender_type_id,
            amount=base_amount,
            tip=data.get("pos_tip", 0.0),
            transaction=self.id,
            currency=self.currency_id,
        )
