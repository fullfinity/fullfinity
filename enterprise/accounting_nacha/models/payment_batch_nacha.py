# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import string

from fullfinity.engine.base import *
from fullfinity.enterprise.accounting.models._bank_codes import aba_routing_is_valid

from ._nacha import NachaEntry, NachaError, build_nacha

ACH_CODE = "ach_nacha"
# A file ID modifier tells apart files sent to one bank on one day: A, B, … then 0–9.
_FILE_ID_MODIFIERS = string.ascii_uppercase + string.digits


class PaymentBatchNacha(Model):
    """The ACH scheme of a Payment Batch: every payment needs a US payee account with a valid
    routing number (proven by a prenote when the journal requires it), and the file is a
    NACHA file. A batch may also carry zero-dollar prenotes that prove new payee accounts."""

    __inherit__ = "PaymentBatch"

    prenote_accounts = ManyToMany(
        "BankAccount",
        related_name="prenote_batches",
        through="FkPaymentBatchPrenote",
        description="Prenotes",
        hint="Vendor accounts this file proves with a zero-dollar test entry.",
        filter="Q(contact__isnull=False) & Q(ach_prenote_status__in=['Not Sent', 'Failed'])",
    )

    async def _is_ach(self):
        await self.fetch_related("payment_method")
        return self.payment_method.code == ACH_CODE

    async def _ach_account_problem(self, account, label):
        """Why `account` cannot receive ACH entries, or None."""
        if not account.routing_number or not aba_routing_is_valid(account.routing_number):
            return t("{label}: the bank account needs a valid nine-digit US routing number.", label=label)
        if not account.account_number:
            return t("{label}: the bank account has no account number.", label=label)
        if account.bank_country_id:
            await account.fetch_related("bank_country")
            if (account.bank_country.code or "").upper() != "USA":
                return t("{label}: ACH pays US bank accounts only.", label=label)
        return None

    async def _payment_problem(self, payment):
        if not await self._is_ach():
            return await super()._payment_problem(payment)
        problem = await super()._payment_problem(payment)
        if problem:
            return problem
        await payment.fetch_related("bank_account", "contact")
        label = payment.number or payment.contact.name
        account = payment.bank_account
        problem = await self._ach_account_problem(account, label)
        if problem:
            return problem
        status = await account._ach_mature_prenote()
        if status == "Failed":
            return t("{label}: the vendor's account was returned ({reason}) — correct it first.",
                     label=label, reason=account.ach_failure or t("failed"))
        await self.fetch_related("journal")
        if self.journal.nacha_require_prenote and status != "Verified":
            return t("{label}: the vendor's account is waiting for its prenote to clear.", label=label)
        return None

    async def action_collect_prenotes(self):
        """Add a prenote for every vendor account about to be paid by ACH that has not been
        proven: accounts of unbatched ACH payments, and of vendors who are paid by ACH."""
        if self.state != "Draft":
            raise UserError(t("Prenotes can only be added to a draft batch."))
        if not await self._is_ach():
            raise UserError(t("Prenotes are part of ACH files only."))
        Account = get_model("BankAccount")
        candidates = await Account.filter(
            Q(contact__isnull=False) & Q(ach_prenote_status="Not Sent")
            & (Q(payments__payment_method=self.payment_method_id, payments__state="Posted",
                 payments__payment_batch__isnull=True)
               | Q(contact__vendor_payment_method=self.payment_method_id))
        ).all()
        await self.fetch_related("prenote_accounts")
        already = {a.id for a in self.prenote_accounts or []}
        added = []
        for account in candidates:
            if account.id in already or await self._ach_account_problem(account, account.name):
                continue
            added.append(account.id)
        if added:
            await self.update(prenote_accounts=[["link", added]])
        return {
            "type": "notify",
            "color": "green" if added else "gray",
            "reload": bool(added),
            "message": t_plural("Added {count} prenote.", "Added {count} prenotes.", count=len(added)),
        }

    async def _other_entry_count(self):
        if not await self._is_ach():
            return await super()._other_entry_count()
        await self.fetch_related("prenote_accounts")
        return len(self.prenote_accounts or [])

    async def _ach_file_id_modifier(self):
        """The next modifier for this bank journal today — each file sent the same day must differ."""
        sent_today = await get_model("PaymentBatch").filter(
            journal=self.journal_id, payment_method=self.payment_method_id,
            state="Generated", generated_date=await company_today(self.company_id),
        ).count()
        return _FILE_ID_MODIFIERS[sent_today % len(_FILE_ID_MODIFIERS)]

    async def _build_bank_file(self):
        if not await self._is_ach():
            return await super()._build_bank_file()
        await self.fetch_related(
            "journal", "payments", "payments__contact", "payments__bank_account",
            "prenote_accounts", "prenote_accounts__contact",
        )
        for account in self.prenote_accounts or []:
            problem = await self._ach_account_problem(account, account.name)
            if problem:
                raise UserError(problem)
        originator = await self.journal._nacha_originator()

        payments = list(self.payments)
        entries = []
        for p in payments:
            ba = p.bank_account
            allocations = await p.report_allocations()
            bills = ", ".join(a["number"] for a in allocations.get("allocations", []) if a.get("number"))
            entries.append(NachaEntry(
                routing_number=ba.routing_number,
                account_number=ba.account_number,
                account_type=ba.account_type,
                amount=p.total_amount,
                name=ba.account_holder or p.contact.name,
                identification=p.number or f"PAY{p.id}",
                remittance=(f"{p.memo} {bills}".strip() if p.memo else bills) or (p.number or ""),
                individual=p.contact.entity_type == "Person",
            ))
        prenotes = list(self.prenote_accounts or [])
        for account in prenotes:
            entries.append(NachaEntry(
                routing_number=account.routing_number,
                account_number=account.account_number,
                account_type=account.account_type,
                amount=0,
                name=account.account_holder or account.contact.name,
                identification=f"PRENOTE{account.id}",
                individual=account.contact.entity_type == "Person",
                prenote=True,
            ))
        try:
            built = build_nacha(
                originator, entries,
                effective_date=self.execution_date,
                created=utc_now(),
                file_id_modifier=await self._ach_file_id_modifier(),
            )
        except NachaError as exc:
            raise UserError(t("The ACH file could not be built: {reason}.", reason=str(exc)))

        for payment, trace in zip(payments, built.trace_numbers):
            await payment.update(ach_trace_number=trace)
        if prenotes:
            await get_model("BankAccount").update(
                prenotes, ach_prenote_status="Pending", ach_prenote_date=self.execution_date, ach_failure=None,
            )
        return f"ach_{self.id}.txt", "text/plain", built.text.encode("ascii")


class FkPaymentBatchPrenote(Model):
    payment_batch = ManyToOne("PaymentBatch", related_name="batch_prenotes", on_delete="CASCADE")
    bank_account = ManyToOne("BankAccount", related_name="account_prenotes", on_delete="CASCADE")
