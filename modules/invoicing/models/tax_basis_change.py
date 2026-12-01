# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *


class TaxBasisChange(Model):
    """From a date, the basis a company's VAT or GST return counts tax on.

    Invoice Basis counts an invoice's or bill's tax when it is dated; Cash Basis when it is
    paid — the UK's VAT Cash Accounting Scheme, Australia's and Ireland's cash basis, New
    Zealand's payments basis, Germany's Ist-Versteuerung. A company with no record is on the
    invoice basis.

    The basis is a history, not a switch, because tax is never counted twice nor un-counted:
    a document dated while the invoice basis applied was reported when dated, so paying it
    after a move to the cash basis reports nothing more; a document dated on the cash basis
    reports as it is paid, and whatever is still unpaid when the company moves back to the
    invoice basis becomes due on the day it moves. A return already filed therefore reads the
    same when it is run again.
    """

    _verbose_name = "Tax Basis Change"
    _name_field = "basis"
    _order_by = ["effective_from DESC"]
    _unique_together = [("company", "effective_from")]

    company = ManyToOne(
        "Company",
        related_name="tax_basis_changes",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    effective_from = Date(
        required=True,
        description="Effective From",
        hint="The first day this basis applies — usually the first day of a tax return period.",
    )
    basis = Selection(
        ["Invoice Basis", "Cash Basis"],
        required=True,
        default="Cash Basis",
        description="Tax Basis",
        hint="Invoice Basis counts tax when the invoice or bill is dated; Cash Basis when it is "
        "paid. Use Cash Basis only if your tax authority allows it for your business.",
    )

    async def history(cls, company_id):
        """The company's changes, oldest first, as (effective_from, basis)."""
        with elevate():
            changes = await cls.filter(company__id=company_id).order_by("effective_from ASC").all()
        return [(change.effective_from, change.basis) for change in changes]

    # A change effective inside a period whose return is filed would rewrite that return —
    # the very thing the history exists to prevent — so the tax lock date closes it: a change
    # on or before it cannot be added, moved there, edited or removed.
    async def _refuse_in_locked_period(cls, company_id, effective_from):
        if not company_id or not effective_from:
            return
        if isinstance(effective_from, str):
            effective_from = date.fromisoformat(effective_from[:10])
        tax_lock = await get_app_config("tax_lock_date", company_id)
        if tax_lock and effective_from <= tax_lock:
            raise UserError(t(
                "A tax basis change effective {date} would change a tax return already filed: "
                "tax is locked through {tax_lock}. Make the change effective after that date.",
                date=readable_date(effective_from), tax_lock=readable_date(tax_lock),
            ))

    async def create(cls, records):
        for record in records:
            company = record.get("company")
            company_id = company if isinstance(company, int) else (company.id if company else env_ctx.get().company_id)
            await cls._refuse_in_locked_period(company_id, record.get("effective_from"))
        return await super().create(records)

    async def update(cls, records, **vals):
        if {"effective_from", "basis", "company"} & set(vals):
            for record in records:
                await cls._refuse_in_locked_period(record.company_id, record.effective_from)
                company = vals.get("company", record.company_id)
                company_id = company if isinstance(company, int) else (company.id if company else None)
                await cls._refuse_in_locked_period(company_id, vals.get("effective_from", record.effective_from))
        return await super().update(records, **vals)

    async def delete(cls, records):
        for record in records:
            await cls._refuse_in_locked_period(record.company_id, record.effective_from)
        return await super().delete(records)
