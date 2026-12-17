# SPDX-License-Identifier: Apache-2.0
"""The One-Stop Shop return: the VAT charged to consumers in other EU countries, per country
of consumption, per rate, per quarter — filed in euros with the home tax authority, which
passes each country its share.

Read from the posted ledger, like the domestic return: the tax lines of taxes that charge a
destination rate (`Tax.eu_vat_rate`). Three things the domestic return never does:

- **Goods and services apart.** The return lists distance sales of goods and services
  separately; each tax line records which it taxed (`JournalEntryLine.supply_type`).
- **Corrections go back to their own quarter.** A credit note for a supply declared in an
  earlier quarter is not netted into this quarter's figures — the return carries no negative
  amounts — but listed as a correction of the quarter it belongs to, per country.
- **Euros, at the period-end rate.** A company keeping its books in another currency
  converts at the rate on the last day of the quarter (Article 366 of the VAT Directive).

Goods are taken as dispatched from the company's own country; dispatches from a warehouse
in another member state are declared in a separate section the return does not produce.
"""

from datetime import date, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.utils import money_is_zero, round_money
from fullfinity.modules.invoicing.models._ledger import check_books, posted_items


# Distance sales of goods and services supplied electronically, to consumers across the EU
# together, below which a business may charge its own VAT (Article 59c of the Directive).
OSS_THRESHOLD_EUR = 10000.0


def _quarter_of(day):
    return (day.month - 1) // 3 + 1


def _quarter_bounds(day):
    first = date(day.year, 3 * (_quarter_of(day) - 1) + 1, 1)
    following = date(first.year + (first.month + 2) // 12, (first.month + 2) % 12 + 1, 1)
    return first, following - timedelta(days=1)


async def _previous_quarter_start():
    first, _end = _quarter_bounds(await company_today())
    return _quarter_bounds(first - timedelta(days=1))[0]


async def _previous_quarter_end():
    first, _end = _quarter_bounds(await company_today())
    return first - timedelta(days=1)


def _period_label(day):
    return f"{day.year} Q{_quarter_of(day)}"


class OssReturnWizard(Model):
    _verbose_name = "OSS Return"
    _transient = True

    date_from = Date(
        description="From Date",
        required=True,
        default=lambda self: _previous_quarter_start(),
    )
    date_to = Date(
        description="To Date",
        required=True,
        default=lambda self: _previous_quarter_end(),
    )
    company = ManyToOne(
        "Company",
        related_name="oss_return_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
    async def action_generate_report(self):
        """Generate the OSS return PDF."""
        data = await self._get_report_data()
        report_action = await get_model("ReportAction").filter(identifier="oss_return_report").first()
        if not report_action:
            raise UserError(t("OSS return report template not found"))
        return {
            "type": "report",
            "report_id": report_action.id,
            "model": "OssReturnWizard",
            "report_data": data,
        }

    async def _to_euro(self, amount):
        """`amount` (company currency) in euros at the period-end rate."""
        euro = await get_model("Currency").filter(name="EUR").include_archived().first()
        if euro is None or self.company.currency is None or self.company.currency.id == euro.id:
            return amount
        return await get_model("CurrencyRate").convert(
            amount, self.company.currency.id, euro.id, self.company.id, as_of_date=self.date_to,
        )

    async def _get_report_data(self):
        await self.fetch_related("company", "company__currency", "company__country")
        await check_books(self.company)
        company_id = self.company.id
        JournalEntryLine = get_model("JournalEntryLine")
        with as_company(company_id):
            rows = await (
                JournalEntryLine.filter(
                    posted_items(company_id, self.date_to, self.date_from)
                    & Q(tax__eu_vat_rate__isnull=False)
                )
                .order_by()
                .annotate(base=Sum("tax_base"), debit=Sum("debit"), credit=Sum("credit"))
                .group_by("tax__eu_vat_rate__id", "supply_type", "entry__id")
                .all()
            )
            documents = {
                document.entry_id: document
                for document in await get_model("FinancialDocument")
                .filter(entry__in=list({row["entry__id"] for row in rows}))
                .all()
            } if rows else {}
        rates = {
            rate.id: rate
            for rate in await get_model("EuVatRate")
            .filter(id__in=list({row["tax__eu_vat_rate__id"] for row in rows}))
            .prefetch_related("country")
            .all()
        } if rows else {}

        current = {}       # (country id, supply, rate) -> [base, vat]
        corrections = {}   # (country id, period) -> vat
        unclassified = 0
        for row in rows:
            rate = rates[row["tax__eu_vat_rate__id"]]
            vat = float(row.get("credit") or 0.0) - float(row.get("debit") or 0.0)
            base = float(row.get("base") or 0.0)
            document = documents.get(row["entry__id"])
            original = await document.original_document() if document is not None else None
            if original is not None and original.date and original.date < self.date_from:
                key = (rate.country.id, _period_label(original.date))
                corrections[key] = corrections.get(key, 0.0) + vat
                continue
            supply = row.get("supply_type")
            if supply is None:
                unclassified += 1
                supply = "Goods"
            bucket = current.setdefault((rate.country.id, supply, rate.rate), [0.0, 0.0])
            bucket[0] += base
            bucket[1] += vat

        countries = {rate.country.id: rate.country for rate in rates.values()}
        # The return is filed in euros, to the euro's own step.
        euro = await get_model("Currency").filter(name="EUR").include_archived().first()
        by_country = {}
        for (country_id, supply, rate), (base, vat) in current.items():
            base, vat = round_money(await self._to_euro(base), euro), round_money(await self._to_euro(vat), euro)
            if money_is_zero(base, euro) and money_is_zero(vat, euro):
                continue
            entry = by_country.setdefault(country_id, {"lines": [], "total_vat": 0.0})
            entry["lines"].append({"supply": supply, "rate": rate, "base": base, "vat": vat})
            entry["total_vat"] = round_money(entry["total_vat"] + vat, euro)

        country_blocks = []
        for country_id, entry in by_country.items():
            country = countries[country_id]
            country_blocks.append({
                "country_code": country.iso_alpha_2(),
                "country": country.name,
                "lines": sorted(entry["lines"], key=lambda l: (l["supply"], -l["rate"])),
                "total_vat": entry["total_vat"],
            })
        country_blocks.sort(key=lambda c: c["country_code"])

        correction_lines = []
        for (country_id, period), vat in corrections.items():
            vat = round_money(await self._to_euro(vat), euro)
            if money_is_zero(vat, euro):
                continue
            country = countries[country_id]
            correction_lines.append({
                "country_code": country.iso_alpha_2(), "country": country.name,
                "period": period, "vat": vat,
            })
        correction_lines.sort(key=lambda c: (c["country_code"], c["period"]))

        total_vat = round_money(
            sum(c["total_vat"] for c in country_blocks) + sum(c["vat"] for c in correction_lines), euro,
        )
        converted = bool(euro and self.company.currency and self.company.currency.id != euro.id)
        year_sales = round_money(await self._to_euro(await self._cross_border_consumer_sales()), euro)
        return {
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "period": _period_label(self.date_from),
            "company_name": self.company.name,
            "company_vat_number": self.company.tax_number or "",
            "countries": country_blocks,
            "corrections": correction_lines,
            "total_vat": total_vat,
            "converted_from": self.company.currency.name if converted else None,
            "unclassified_lines": unclassified,
            "unclassified_note": t_plural(
                "{count} line had no product, so it is reported as goods. Check it before filing.",
                "{count} lines had no product, so they are reported as goods. Check them before filing.",
                count=unclassified,
            ) if unclassified else "",
            "year_to_date_sales": year_sales,
            "threshold": OSS_THRESHOLD_EUR,
            "above_threshold": year_sales > OSS_THRESHOLD_EUR,
        }

    async def _cross_border_consumer_sales(self):
        """Taxable sales to consumers in other EU countries in the calendar year so far, in
        the company's currency — what the €10,000 threshold is measured against.

        Everything charged a destination rate, plus goods charged the company's own VAT to a
        consumer (no VAT number) elsewhere in the EU: a business below the threshold that
        has not registered sells that way. A service supplied electronically before
        registering cannot be told apart from any other service on the ledger, so it is not
        counted — add it yourself if you sold one.
        """
        company_id = self.company.id
        year_start = date(self.date_to.year, 1, 1)
        eu = await get_model("CountryGroup").filter(identifier="country_group_eu").prefetch_related(
            "countries"
        ).first()
        elsewhere = [c.id for c in (eu.countries if eu else []) if c.id != self.company.country_id]
        side = Q(tax_side="Sale") | (Q(tax_side__isnull=True) & Q(entry__journal__type="Sale"))
        JournalEntryLine = get_model("JournalEntryLine")
        with as_company(company_id):
            destination = await (
                JournalEntryLine.filter(
                    posted_items(company_id, self.date_to, year_start) & Q(tax__eu_vat_rate__isnull=False)
                )
                .order_by().annotate(base=Sum("tax_base")).group_by("company__id").all()
            )
            home = await (
                JournalEntryLine.filter(
                    posted_items(company_id, self.date_to, year_start)
                    & side
                    & Q(tax__eu_vat_rate__isnull=True)
                    & Q(tax__vat_category__in=["Standard Rate", "Zero Rated"])
                    & Q(supply_type="Goods")
                    & Q(contact__country__id__in=elsewhere)
                    & (Q(contact__tax_number__isnull=True) | Q(contact__tax_number=""))
                )
                .order_by().annotate(base=Sum("tax_base")).group_by("company__id").all()
            ) if elsewhere else []
        return sum(float(row.get("base") or 0.0) for row in list(destination) + list(home))


class TaxReturnWizardOss(Model):
    __inherit__ = "TaxReturnWizard"

    async def _tax_positions(self, by_region=False, by_component=False):
        """The domestic return without the VAT charged at other countries' rates: it is
        declared — and paid — on the One-Stop Shop return, so on both it would be paid twice.
        Takes the base's arguments as they are: it filters rows, whatever they are split by."""
        return [
            position for position in await super()._tax_positions(by_region=by_region, by_component=by_component)
            if not position["tax"].eu_vat_rate_id
        ]
