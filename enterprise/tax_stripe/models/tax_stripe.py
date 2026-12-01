# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class TaxStripe(Model):
    """A tax Stripe charged in one jurisdiction at one rate, kept as an ordinary tax.

    Stripe answers each invoice line with a breakdown by jurisdiction — the state, then the
    county, city and special district on top of it. Each becomes a tax on the line, so the
    invoice prints each jurisdiction's tax, the journal entry books it to the tax payable,
    and the tax report groups sales tax by jurisdiction without knowing Stripe exists. One
    tax per company, jurisdiction and rate: when a rate changes, a new tax is made and the
    documents issued at the old rate keep it."""

    __inherit__ = "Tax"

    stripe_tax_key = Char(
        max_length=255, index=True, readonly=True, clone=False,
        description="Stripe Jurisdiction",
        hint="Set on a tax Stripe Tax created: which company, jurisdiction and rate it stands for.",
    )

    async def stripe_jurisdiction_tax(cls, company_id, entry, line_amount):
        """The tax for one entry of a line's Stripe breakdown, made on first use.

        A jurisdiction can tax only part of a line (a reduced taxable basis, a portion of a
        bundle exempt): Stripe then reports a taxable amount below the line's. The tax is
        made at the rate that charges that on the whole line — named for both — so the
        books charge exactly what Stripe did."""
        jurisdiction, rate = entry["jurisdiction"], entry["rate"]
        percentage = float(rate.get("percentage_decimal") or 0)
        share = 1.0
        if line_amount and entry["taxable_amount"] and abs(entry["taxable_amount"] - line_amount) > 1e-9:
            share = entry["taxable_amount"] / line_amount
        effective = round(percentage * share, 6)
        level = jurisdiction.get("level") or ""
        place = jurisdiction.get("display_name") or jurisdiction.get("state") or jurisdiction.get("country") or ""
        kind = rate.get("display_name") or t("Sales Tax")
        key = "|".join(str(part) for part in (
            company_id, jurisdiction.get("country") or "", jurisdiction.get("state") or "", level,
            place, rate.get("tax_type") or "", effective,
        ))
        with as_company(company_id), elevate():
            existing = await cls.filter(stripe_tax_key=key).first()
            if existing is not None:
                return existing
            name = f"{place} {kind} {percentage:g}%"
            if share != 1.0:
                name = t("{name} on {share}% of the price", name=name, share=f"{share * 100:g}")
            account = await get_model("Account").resolve_role("tax_payable", company_id=company_id)
            return (await cls.create(
                name=name[:255],
                rate=effective,
                computation_method="Exclusive",
                applies_on="Sale",
                affect_subsequent_taxes=False,
                stripe_tax_key=key,
                companies=[["link", [company_id]]],
                distribution_lines=[["create", {
                    "account": account.id, "refund_account": account.id, "percentage": 100,
                }]],
            ))[0]
