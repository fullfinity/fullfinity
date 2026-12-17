# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FinancialDocumentOss(Model):
    __inherit__ = "FinancialDocument"

    async def original_document(self):
        """The invoice a credit note reverses, when it names one this company issued."""
        if self.type != "Credit Note" or not self.source_document:
            return None
        return await (
            get_model("FinancialDocument")
            .filter(company=self.company_id, number=self.source_document, type="Customer Invoice")
            .first()
        )

    async def oss_rate_date(self):
        """The date whose rates this document charges: its supply date (else its date) — or,
        for a credit note, that of the invoice it reverses, which it corrects."""
        document = await self.original_document() or self
        return document.supply_date or document.date or await company_today(document.company_id)

    async def _validate_treatments_for_posting(self):
        """Refuse a destination-country rate that was not in force when the supply was made.

        The rate a line charges an EU consumer is chosen when the line is written. An invoice
        drafted before a country's rate change and posted after it, or dated back across one,
        would otherwise charge — and report — a rate the law no longer (or did not yet)
        set, with nothing anywhere to say so.
        """
        await super()._validate_treatments_for_posting()
        if not self._is_issued_document():
            return
        EuVatRate = get_model("EuVatRate")
        on = None
        for line in self.lines or []:
            if line.display_type != "Product":
                continue
            for tax in line.taxes or []:
                if not tax.eu_vat_rate_id:
                    continue
                if on is None:
                    on = await self.oss_rate_date()
                await tax.fetch_related("eu_vat_rate", "eu_vat_rate__country")
                charged = tax.eu_vat_rate
                in_force = await EuVatRate.rate_in_force(charged.country_id, charged.tier, on)
                if in_force is not None and in_force.id == charged.id:
                    continue
                if in_force is None:
                    raise UserError(t(
                        "{tax} charges a rate {country} applies from {start}, but this supply "
                        "was made on {supplied}.",
                        tax=tax.name, country=charged.country.name,
                        start=readable_date(charged.date_from), supplied=readable_date(on),
                    ))
                raise UserError(t(
                    "{country} charged {rate}% on {supplied}, not the {charged}% of {tax} on "
                    "\"{line}\". Choose the {rate}% tax for that line.",
                    country=charged.country.name, rate=f"{in_force.rate:g}",
                    supplied=readable_date(on), charged=f"{charged.rate:g}", tax=tax.name,
                    line=line.description or "",
                ))
