# SPDX-License-Identifier: Apache-2.0
"""Singapore partial exemption: how much input tax a business that also makes exempt supplies
may claim — IRAS e-Tax Guide "Partial Exemption and Input Tax Recovery" (9th ed., 30 Jan 2026).

Every tax says which kind of supply or purchase it is (`sg_partial_exemption_class`). For a
period, Apportion Input Tax (Invoicing → Reports) works out:
- the de minimis rule (para 3.2): exempt supplies of at most $40,000 a month on average AND at
  most 5% of all taxable and exempt supplies — then all input tax is claimable;
- otherwise (para 7.1): input tax for non-regulation 33 exempt supplies is not claimable; for
  regulation 33 exempt supplies it is, unless the business is a regulation 34 business or
  fails the regulation 35 test (non-regulation 33 exempt supplies above 5% of all supplies);
  residual input tax is claimable by the recovery ratio — taxable (+ regulation 33 exempt,
  when they are claimable) over total supplies, rounded to a whole percent (para 7.2), with
  reverse-charge, customer-accounting and marketplace supplies left out (N1);
and books what is not claimable out of the input tax account into an expense, dated the last
day of the period, so Box 7 and the books both show only what is claimed. It posts only the
difference from what earlier runs over the same dates already posted — so running it over the
whole longer period (the tax year, para 8) after the quarters books exactly the annual
adjustment, and running it twice posts nothing.
"""
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float

CLASSES = [
    "Taxable Supply",
    "Regulation 33 Exempt Supply",
    "Non-Regulation 33 Exempt Supply",
    "Excluded Supply",
    "Taxable Purchase",
    "Regulation 33 Exempt Purchase",
    "Non-Regulation 33 Exempt Purchase",
    "Residual Purchase",
]
_DISALLOWABLE = ("Regulation 33 Exempt Purchase", "Non-Regulation 33 Exempt Purchase", "Residual Purchase")


class TaxSgPartialExemption(Model):
    __inherit__ = "Tax"

    sg_partial_exemption_class = Selection(
        choices=CLASSES,
        description="Partial Exemption Class",
        hint="What Singapore partial exemption counts this tax as: a taxable or exempt supply, "
        "or a purchase for taxable, exempt or both kinds of supply (residual).",
    )


class JournalEntrySgApportionment(Model):
    __inherit__ = "JournalEntry"

    sg_input_tax_apportionment = Boolean(
        default=False,
        description="Input Tax Apportionment",
        readonly=True,
        hint="Posted by Apportion Input Tax: the input tax a partly exempt business may not claim.",
    )


class ConfigurationSgPartialExemption(Model):
    __inherit__ = "Configuration"

    sg_partial_exemption_business = Selection(
        choices=["Other Business", "Regulation 34 Business"],
        default="Other Business",
        description="Partial Exemption Business Type",
        hint="A Regulation 34 Business is a bank, finance company, insurer, moneylender, "
        "pawnbroker or similar business listed in regulation 34 of the GST (General) "
        "Regulations: it may not claim input tax for its regulation 33 exempt supplies.",
        company_scoped=True, groups=["invoicing_admin"],
    )


class SgInputTaxApportionmentWizard(Model):
    """Apportion Input Tax, for a quarter or a longer period — see the module docstring."""

    _verbose_name = "Apportion Input Tax"
    _transient = True

    date_from = Date(description="From Date", required=True)
    date_to = Date(description="To Date", required=True)
    company = ManyToOne(
        "Company",
        related_name="sg_apportionment_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )

    @Model.client_callable
    async def action_sg_apportion_input_tax(self):
        result = await self._sg_apportionment()
        if not result["posted"]:
            message = t(
                "Nothing to adjust: the input tax already booked for these dates is what may be "
                "claimed (recovery ratio {ratio}%).",
                ratio=result["ratio"],
            )
            return {"type": "notify", "message": message, "color": "blue"}
        return {
            "type": "notify",
            "message": t(
                "Booked {amount} of input tax that may not be claimed (recovery ratio {ratio}%).",
                amount=result["posted"], ratio=result["ratio"],
            ),
            "color": "green",
        }

    async def _sg_apportionment(self):
        """Work out and book the period's non-claimable input tax. Returns {ratio, de_minimis,
        disallowed (per tax id), posted (total booked by this run)}."""
        await self.fetch_related("company", "company__currency")
        company = self.company
        step = (company.currency.rounding if company.currency else None) or 0.01
        JournalEntryLine = get_model("JournalEntryLine")
        period = (
            Q(company__id=company.id) & Q(entry__state="Posted")
            & Q(entry__date__gte=self.date_from) & Q(entry__date__lte=self.date_to)
        )
        # Supplies, by class: the base of every sale-side tax line (credit notes negative).
        supplies = {cls: 0.0 for cls in CLASSES}
        with as_company(company.id):
            for line in await JournalEntryLine.filter(
                period & Q(tax__sg_partial_exemption_class__isnull=False) & Q(tax__applies_on="Sale")
            ).prefetch_related("tax").all():
                supplies[line.tax.sg_partial_exemption_class] += line.tax_base
            # Box 3 also holds the net realised exchange difference, a regulation 33 exempt
            # supply; read it from the return's own box so the two never disagree.
            localization = await get_model("CompanyConfig").get_value("fiscal_localization", company.id)
            tax_return = await get_model("TaxReturnWizard").new({
                "date_from": self.date_from, "date_to": self.date_to, "company": company.id,
            })
            boxes = {box["code"]: box["value"] for box in await tax_return.compute_box_report(localization)}
        exempt_total = boxes.get("3", 0.0)
        non_reg33 = supplies["Non-Regulation 33 Exempt Supply"]
        reg33 = exempt_total - non_reg33
        taxable = supplies["Taxable Supply"]
        total = taxable + exempt_total
        months = (self.date_to.year - self.date_from.year) * 12 + self.date_to.month - self.date_from.month + 1
        de_minimis = exempt_total <= 40000.0 * months and (total <= 0 or exempt_total <= 0.05 * total)
        reg34 = (
            await get_model("Configuration").get_config("sg_partial_exemption_business", company.id)
        ) == "Regulation 34 Business"
        reg35 = total <= 0 or non_reg33 <= 0.05 * total
        reg33_claimable = not reg34 and reg35
        numerator = taxable + (reg33 if reg33_claimable else 0.0)
        ratio = 100 if de_minimis or total <= 0 else int(round_float(100.0 * numerator / total, rounding=1))
        ratio = max(0, min(100, ratio))

        # Input tax of the partly claimable classes, as booked — and what earlier runs took out.
        incurred, already = {}, {}
        with as_company(company.id):
            for line in await JournalEntryLine.filter(
                period & Q(tax__sg_partial_exemption_class__in=list(_DISALLOWABLE))
                & (Q(tax_side="Purchase") | Q(tax_side__isnull=True))
            ).prefetch_related("tax", "entry").all():
                bucket = already if line.entry.sg_input_tax_apportionment else incurred
                bucket[line.tax_id] = bucket.get(line.tax_id, 0.0) + (line.debit - line.credit) * (
                    -1.0 if bucket is already else 1.0
                )
        Tax = get_model("Tax")
        taxes = {tax.id: tax for tax in await Tax.filter(id__in=list(set(incurred) | set(already))).prefetch_related("distribution_lines").all()}
        disallowed = {}
        for tax_id, amount in incurred.items():
            cls = taxes[tax_id].sg_partial_exemption_class
            if de_minimis:
                share = 0.0
            elif cls == "Non-Regulation 33 Exempt Purchase":
                share = 1.0
            elif cls == "Regulation 33 Exempt Purchase":
                share = 0.0 if reg33_claimable else 1.0
            else:
                share = 1.0 - ratio / 100.0
            disallowed[tax_id] = round_float(amount * share, rounding=step)
        deltas = {
            tax_id: round_float(disallowed.get(tax_id, 0.0) - already.get(tax_id, 0.0), rounding=step)
            for tax_id in set(disallowed) | set(already)
        }
        deltas = {tax_id: delta for tax_id, delta in deltas.items() if abs(delta) >= step / 2}
        posted = round_float(sum(deltas.values()), rounding=step)
        if deltas:
            await self._sg_book_apportionment(deltas, taxes)
        return {"ratio": ratio, "de_minimis": de_minimis, "disallowed": disallowed, "posted": posted}

    async def _sg_book_apportionment(self, deltas, taxes):
        """Credit the input tax account (under each tax, so Box 7 drops by it) and debit the
        non-claimable expense — or the reverse, where a longer period gives some back."""
        company = self.company
        Account = get_model("Account")
        expense = await Account.filter(identifier="gst_not_claimable").first()
        if expense is None:
            expense = await Account.resolve_role("tax_payable", company_id=company.id, required=True)
        journal = await get_model("Journal").resolve_default(company.id, "Miscellaneous")
        step = (company.currency.rounding if company.currency else None) or 0.01
        JournalEntryLine = get_model("JournalEntryLine")
        label = t("Input tax not claimable ({start} to {end})", start=readable_date(self.date_from), end=readable_date(self.date_to))
        with as_company(company.id), elevate():
            entry = (await get_model("JournalEntry").create(
                date=self.date_to, journal=journal.id, currency=company.currency_id, state="Draft",
                reference=label, sg_input_tax_apportionment=True,
            ))[0]
            total = 0.0
            for tax_id, delta in deltas.items():
                tax = taxes[tax_id]
                account_id = tax.distribution_lines[0].account_id if tax.distribution_lines else None
                if account_id is None:
                    continue
                amount = round_float(delta, rounding=step)
                await JournalEntryLine.create(
                    entry=entry.id, account=account_id, label=f"{tax.name} — {label}",
                    debit=max(-amount, 0.0), credit=max(amount, 0.0), tax=tax.id, tax_side="Purchase",
                )
                total += amount
            await JournalEntryLine.create(
                entry=entry.id, account=expense.id, label=label,
                debit=max(total, 0.0), credit=max(-total, 0.0),
            )
            await entry.post()
