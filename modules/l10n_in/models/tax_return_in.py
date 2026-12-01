# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float

# GSTR-3B Table 3.2 sorts the buyers it lists by how GST treats them.
_TABLE_3_2_CATEGORIES = {
    "Unregistered Business": "Unregistered Persons",
    "Consumer": "Unregistered Persons",
    "Composition Dealer": "Composition Taxable Persons",
    "UIN Holder": "UIN Holders",
}


class TaxReturnWizardIndia(Model):
    __inherit__ = "TaxReturnWizard"

    async def _get_report_data(self):
        data = await super()._get_report_data()
        await self.fetch_related("company")
        localization_id = await get_model("CompanyConfig").get_value("fiscal_localization", self.company.id)
        module = await get_model("Module").filter(id=localization_id).first() if localization_id else None
        data["in_table_3_2"] = (
            await self._in_gstr3b_table_3_2() if module is not None and module.identifier == "l10n_in" else None
        )
        return data

    async def _in_gstr3b_table_3_2(self):
        """GSTR-3B Table 3.2: of the taxable supplies in 3.1(a), the inter-State ones made to
        unregistered persons, composition taxable persons and UIN holders, by place of supply
        — its taxable value and integrated tax. A supply is inter-State when its place of
        supply is not the state it was made from (the journal's establishment, else the
        company's). A credit note takes its value back off. Rows ordered by state code."""
        company = self.company
        await company.fetch_related("state")
        documents = await get_model("FinancialDocument").filter(
            Q(company=company.id) & Q(state="Posted") & Q(type__in=["Customer Invoice", "Credit Note"])
            & Q(date__gte=self.date_from) & Q(date__lte=self.date_to) & Q(place_of_supply__isnull=False)
            & Q(entry__isnull=False)
        ).prefetch_related("contact", "contact__parent", "place_of_supply", "journal").all()
        made_to = {}
        for document in documents:
            origin = document.journal.establishment_state_id if document.journal else None
            origin = origin or company.state_id
            if document.place_of_supply_id == origin:
                continue
            buyer = document.contact.parent or document.contact
            category = _TABLE_3_2_CATEGORIES.get(buyer.gst_treatment)
            if category:
                made_to[document.entry_id] = (document.place_of_supply, category)
        if not made_to:
            return []
        lines = await get_model("JournalEntryLine").filter(
            Q(entry__in=list(made_to)) & Q(tax__isnull=False) & Q(tax__vat_category="Standard Rate")
        ).all()
        labels = {
            "Unregistered Persons": t("Unregistered Persons"),
            "Composition Taxable Persons": t("Composition Taxable Persons"),
            "UIN Holders": t("UIN Holders"),
        }
        rows = {}
        for line in lines:
            state, category = made_to[line.entry_id]
            row = rows.setdefault((state.id, category), {
                "place_of_supply": f"{state.tax_code}-{state.name}" if state.tax_code else state.name,
                "code": state.tax_code or "",
                "category": category,
                "category_label": labels[category],
                "taxable_value": 0.0,
                "igst": 0.0,
            })
            row["taxable_value"] += line.tax_base
            row["igst"] += line.credit - line.debit
        await company.fetch_related("currency")
        step = (company.currency.rounding if company.currency else None) or 0.01
        for row in rows.values():
            row["taxable_value"] = round_float(row["taxable_value"], rounding=step)
            row["igst"] = round_float(row["igst"], rounding=step)
        return sorted(rows.values(), key=lambda row: (row["code"], row["category"]))
