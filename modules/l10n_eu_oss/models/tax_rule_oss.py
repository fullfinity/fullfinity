# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *


# A company's own taxes are replaced only where they charge VAT: an exempt supply stays
# exempt wherever the consumer lives, and a tax that is not VAT is not the One-Stop Shop's.
_CHARGED_VAT = ("Standard Rate", "Zero Rated")


class TaxRuleOss(Model):
    __inherit__ = "TaxRule"

    charges_destination_vat = Boolean(
        default=False,
        description="Charge the Customer's Country VAT",
        hint="EU One-Stop Shop: replace your VAT with the rate the customer's country charges "
        "the product's EU VAT category. Applies to goods, and to services supplied "
        "electronically; other services keep your own VAT.",
    )

    async def map_tax(self, taxes: list, product=None) -> list:
        if not self.charges_destination_vat:
            return await super().map_tax(taxes, product=product)
        return await self._destination_taxes(list(taxes or []), product)

    async def _destination_taxes(self, taxes, product):
        """`taxes` as this rule's country charges them to a consumer there.

        A line with no product, or a service not supplied electronically, is taxed where the
        seller is, so its taxes stand: there is nothing on it saying the supply moved.
        """
        if product is None or not self.country_id:
            return taxes
        if product.supply_type == "Services" and not product.electronic_service:
            return taxes
        EuVatRate = get_model("EuVatRate")
        tier = await EuVatRate.tier_for(product, self.country_id)
        row = await EuVatRate.rate_in_force(self.country_id, tier, date.today())
        if row is None:
            await self.fetch_related("country")
            raise UserError(t(
                "No {tier} VAT rate is on file for {country}.", tier=t(tier), country=self.country.name,
            ))
        Tax = get_model("Tax")
        result, seen = [], set()
        for tax in taxes:
            if tax.applies_on == "Purchase" or tax.self_assessed or tax.vat_category not in _CHARGED_VAT:
                result.append(tax)
                continue
            destination = await Tax.filter(
                identifier=row.tax_identifier(tax.computation_method, self.company_id)
            ).first()
            if destination is None:
                raise UserError(t(
                    "There is no One-Stop Shop tax for {rate} with prices {method}. Save the EU "
                    "One-Stop Shop setting again to create the taxes for this company's prices.",
                    rate=row.name, method=t(tax.computation_method).lower(),
                ))
            if destination.id not in seen:
                seen.add(destination.id)
                result.append(destination)
        return result

    async def register_oss_company(cls, company_id):
        """Give `company_id` what charging EU consumers their own country's VAT needs: a tax
        for every destination rate, and a rule per other member state that routes a consumer
        there to it. Idempotent — run again it creates only what is missing (a rate shipped
        since, an inclusive price list added since) and re-activates rules archived by a
        deregistration. Returns the number of rules active afterwards.

        Runs elevated: taxes and rules are accounting setup, created for the company whatever
        the saving user can read.
        """
        company = await get_model("Company").filter(id=company_id).prefetch_related("country").first()
        eu = await get_model("CountryGroup").filter(identifier="country_group_eu").prefetch_related(
            "countries"
        ).first()
        eu_countries = list(eu.countries if eu else [])
        if company is None or company.country is None or company.country.id not in {c.id for c in eu_countries}:
            raise UserError(t(
                "The One-Stop Shop is for businesses established in the EU. Set {company}'s "
                "country to an EU member state first.",
                company=company.name if company else "",
            ))
        await get_model("EuVatRate").ensure_company_taxes(company)
        with as_company(company_id):
            count = 0
            for country in sorted(eu_countries, key=lambda c: c.name):
                if country.id == company.country.id:
                    continue
                identifier = f"l10n_eu_oss_rule_{country.iso_alpha_2().lower()}_c{company_id}"
                existing = await cls.filter(identifier=identifier).include_archived().first()
                if existing is not None:
                    if not existing.active:
                        await existing.update(active=True)
                    count += 1
                    continue
                await cls.create(
                    identifier=identifier,
                    company=company_id,
                    name=t("{country} consumers (OSS)", country=country.name),
                    # After the business rules a localization ships (a customer with a VAT
                    # number is reverse-charged, not charged OSS) — and the rule requires
                    # there be no number, so a pack without those rules is safe too.
                    sequence=20,
                    auto_apply=True,
                    tax_id_absent=True,
                    country=country.id,
                    charges_destination_vat=True,
                    notes=t(
                        "One-Stop Shop: consumers in {country} are charged {country}'s VAT on "
                        "goods and on services supplied electronically, at the rate for the "
                        "product's EU VAT category. Other services keep your own VAT.",
                        country=country.name,
                    ),
                )
                count += 1
        return count

    async def deregister_oss_company(cls, company_id):
        """Stop routing `company_id`'s EU consumers to their own country's VAT. The rules are
        archived, not deleted — the documents that used them still name them — and the taxes
        stay, since posted lines and the returns already filed reference them. Returns the
        number of rules archived."""
        with as_company(company_id):
            rules = await cls.filter(company=company_id, charges_destination_vat=True, active=True).all()
            for rule in rules:
                await rule.update(active=False)
        return len(rules)
