# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import base64

from fullfinity.engine.base import *

from ._check_text import build_positive_pay


class PositivePayFile(Model):
    """The file that tells the bank which checks were issued and which were voided, so it pays
    only those. Generating it takes every check of the journal not yet reported: a new issue,
    and a void of a check already reported (a check voided before it was ever reported is
    sent as a void only)."""

    _verbose_name = "Positive Pay File"
    _order_by = ["id DESC"]
    _track = True

    _controlled_edits = [{
        "exclusions": ["state", "file", "generated_date", "check_count"],
        "condition": "Q(state='Generated')",
    }]

    name = Char(max_length=64, description="Reference")
    state = Selection(choices=["Draft", "Generated"], default="Draft", description="Status", clone=False)
    journal = ManyToOne(
        "Journal", related_name="positive_pay_files", on_delete="RESTRICT", required=True,
        description="Bank Journal", filter="Q(type='Bank')",
    )
    company = ManyToOne(
        "Company", related_name="positive_pay_files", on_delete="CASCADE", required=True,
        default=lambda self: get_user_company(self), description="Company",
    )
    file = File(description="Positive Pay File", public=False)
    generated_date = Date(description="Generated On")
    check_count = Integer(default=0, description="Checks")

    async def create(cls, records):
        for vals in records:
            if not vals.get("name"):
                vals["name"] = f"PPAY-{await company_today(vals.get('company')):%Y%m%d}"
        return await super().create(records)

    async def _default_get(cls, context=None):
        # Open on the bank journal checks are printed from (editable) rather than a required
        # blank — `Journal.resolve_default` already knows the answer.
        defaults = await super()._default_get(context)
        await get_model("Journal").apply_defaults(defaults, {"journal": 'Bank'})
        return defaults

    async def action_generate(self):
        if self.state != "Draft":
            raise UserError(t("This file has already been generated."))
        await self.fetch_related("journal", "journal__bank_account")
        journal = self.journal
        account = journal.bank_account
        if not account or not account.account_number:
            raise UserError(t(
                "Journal {journal}: set its bank account, with the account number, before sending Positive Pay.",
                journal=journal.name,
            ))
        IssuedCheck = get_model("IssuedCheck")
        to_issue = await IssuedCheck.filter(
            journal=journal.id, state="Issued", issue_reported__isnull=True,
        ).prefetch_related("payee").all()
        to_void = await IssuedCheck.filter(
            journal=journal.id, state="Voided", void_reported__isnull=True,
        ).prefetch_related("payee").all()
        if not to_issue and not to_void:
            raise UserError(t("Every check on this journal has already been reported to the bank."))

        rows = [
            {"account": account.account_number, "number": c.number, "date": c.issue_date,
             "amount": c.amount, "payee": c.payee.name if c.payee else "", "voided": False}
            for c in to_issue
        ] + [
            {"account": account.account_number, "number": c.number, "date": c.issue_date,
             "amount": c.amount, "payee": c.payee.name if c.payee else "", "voided": True}
            for c in to_void
        ]
        rows.sort(key=lambda r: (int(r["number"]) if r["number"].isdigit() else 0, r["voided"]))
        text = build_positive_pay(
            rows,
            date_format=journal.positive_pay_date_format,
            amount_format=journal.positive_pay_amount_format,
            header=journal.positive_pay_header,
            include_payee=journal.positive_pay_include_payee,
            issue_code=journal.positive_pay_issue_code or "I",
            void_code=journal.positive_pay_void_code or "V",
        )
        if to_issue:
            await IssuedCheck.update(to_issue, issue_reported=self.id)
        if to_void:
            # A check voided before it was ever reported is never sent as an issue.
            unreported = [c for c in to_void if not c.issue_reported_id]
            if unreported:
                await IssuedCheck.update(unreported, issue_reported=self.id)
            await IssuedCheck.update(to_void, void_reported=self.id)
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        await self.update(
            file=f"positive_pay_{self.id}.csv;text/csv;base64,{b64}",
            state="Generated", generated_date=await company_today(self.company_id), check_count=len(rows),
        )
        return {
            "type": "notify",
            "message": t_plural("Positive Pay file generated ({count} check).",
                                "Positive Pay file generated ({count} checks).", count=len(rows)),
        }
