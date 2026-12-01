# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime, timezone

from fullfinity.engine.base import *

from ._pain001 import build_pain001

SEPA_CODE = "sepa_ct"


class PaymentBatchSepa(Model):
    """The SEPA credit transfer scheme of a Payment Batch: every payment needs a recipient
    IBAN, the paying bank journal's account needs one too, and the file is an ISO 20022
    pain.001 credit-transfer initiation."""

    __inherit__ = "PaymentBatch"

    async def _is_sepa(self):
        await self.fetch_related("payment_method")
        return self.payment_method.code == SEPA_CODE

    async def _payment_problem(self, payment):
        if not await self._is_sepa():
            return await super()._payment_problem(payment)
        problem = await super()._payment_problem(payment)
        if problem:
            return problem
        await payment.fetch_related("bank_account")
        if not payment.bank_account.iban:
            return t("Payment {ref} has no recipient IBAN.", ref=payment.number or payment.id)
        return None

    async def _build_bank_file(self):
        if not await self._is_sepa():
            return await super()._build_bank_file()
        await self.fetch_related(
            "journal", "journal__bank_account", "company",
            "payments", "payments__contact", "payments__bank_account",
        )
        debtor = self.journal.bank_account
        if not debtor or not debtor.iban:
            raise UserError(t("The bank journal has no bank account with an IBAN. Set one on the journal first."))

        tx = []
        for p in self.payments:
            ba = p.bank_account
            creditor_name = (p.contact.name if p.contact else None) or ba.account_holder or "Beneficiary"
            tx.append({
                "end_to_end_id": (p.number or f"PMT{p.id}")[:35],
                "amount": p.total_amount,
                "creditor_name": creditor_name,
                "creditor_iban": ba.iban,
                "creditor_bic": ba.bic,
                "remittance": p.memo or p.number or "",
            })

        now = datetime.now(timezone.utc)
        msg_id = f"SEPA{self.company_id or 0}-{self.id}-{now.strftime('%Y%m%d%H%M%S')}"
        xml = build_pain001(
            msg_id=msg_id,
            created_iso=now.strftime("%Y-%m-%dT%H:%M:%S"),
            execution_date=self.execution_date,
            debtor_name=self.company.name,
            debtor_iban=debtor.iban,
            debtor_bic=debtor.bic,
            payments=tx,
            currency="EUR",
        )
        return f"sepa_{self.id}.xml", "application/xml", xml.encode("utf-8")
