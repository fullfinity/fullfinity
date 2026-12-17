# SPDX-License-Identifier: Apache-2.0
"""The EU member states' VAT rates, and which one each kind of product is charged.

Three tables, each answering one question:

- **EuVatRate** — what a rate tier of a country IS, from a date. A rate change is a new row
  with a later `date_from`, never an edit, so an invoice dated before the change still
  resolves the rate it was charged and the return for that quarter still adds up.
- **EuVatCategoryRate** — which tier a product category falls in, per country. Books are
  "Reduced" in Germany (7%), "Super-Reduced" in France (5.5%) and "Zero" in Ireland: the
  same product is charged three different rates, and no rate table keyed by the seller's
  own rates could say so.
- **EuVatProductRate** — a product the category gets wrong in one country. Categories are
  coarse on purpose (a country that splits foodstuffs over three rates still reads most of
  them right); the exception is recorded against the product, once, instead of
  multiplying categories until each one is true everywhere.

The rates are shipped data (`data/eu_vat_rates.yaml`), sourced from the Commission's
published table; a change in law ships as a new dated row.
"""

from fullfinity.engine.base import *


# Product categories, as Annex III of the VAT Directive lets a member state reduce them.
EU_VAT_CATEGORIES = [
    "Standard",
    "Foodstuffs",
    "Books",
    "E-Books",
    "Newspapers & Periodicals",
    "Pharmaceuticals",
    "Medical Devices",
    "Children's Clothing",
    "Sanitary Products",
    "Plants & Flowers",
]

# A member state's rate tiers. "Parking" is the transitional rate some states keep for
# goods that were reduced before 1991; "Zero" is a rate with the right to deduct.
EU_VAT_TIERS = ["Standard", "Reduced", "Second Reduced", "Super-Reduced", "Parking", "Zero"]


class EuVatRate(Model):
    _verbose_name = "EU VAT Rate"
    _order_by = ["country ASC", "tier ASC", "date_from DESC"]
    _name_field = "name"

    name = Char(
        max_length=128,
        description="Name",
        calculate="compute_name",
        store=True,
    )
    country = ManyToOne(
        "Country",
        related_name="eu_vat_rates",
        required=True,
        description="Country",
        on_delete="RESTRICT",
        searchable=True,
    )
    tier = Selection(
        choices=EU_VAT_TIERS,
        required=True,
        description="Rate Tier",
    )
    rate = Float(
        required=True,
        description="Rate (%)",
    )
    date_from = Date(
        required=True,
        description="In Force From",
        hint="The first day this rate applies. A change in law is a new row from its own date, "
        "so documents dated before it keep the rate they were charged.",
    )
    date_to = Date(
        description="In Force Until",
        hint="The last day this rate applies, when the law abolished it rather than replacing "
        "it with a new rate of the same tier. Blank while it is in force.",
    )
    source = Char(
        max_length=255,
        description="Source",
        hint="Where this rate was taken from",
    )

    @Model.calculate("country", "tier", "rate")
    async def compute_name(self):
        await self.fetch_related("country")
        for record in self:
            country = record.country.name if record.country else ""
            record.name = f"{country} {record.tier} {record.rate:g}%"

    async def rate_in_force(cls, country_id, tier, on=None):
        """The row of `country_id`'s `tier` in force on `on` (the acted-for company's today when
        omitted), or None."""
        on = on or await company_today()
        return await (
            cls.filter(
                Q(country=country_id) & Q(tier=tier) & Q(date_from__lte=on)
                & (Q(date_to__isnull=True) | Q(date_to__gte=on))
            )
            .order_by("date_from DESC")
            .first()
        )

    async def tier_for(cls, product, country_id):
        """The rate tier `product` is charged in `country_id`: its own exception there, else
        its category's tier, else the standard rate."""
        override = await get_model("EuVatProductRate").filter(product=product.id, country=country_id).first()
        if override is not None:
            return override.tier
        mapped = await get_model("EuVatCategoryRate").filter(
            country=country_id, category=product.eu_vat_category or "Standard",
        ).first()
        return mapped.tier if mapped is not None else "Standard"

    def tax_identifier(self, method, company_id):
        """The identifier of the company's tax that charges this rate, priced `method`."""
        return f"{self.identifier}_{method.lower()}_c{company_id}"

    async def ensure_company_taxes(cls, company):
        """Create `company`'s taxes for every destination rate it lacks one for.

        One tax per rate row and price method. Exclusive always; inclusive too when the
        company prices anything VAT-inclusive, so a consumer's price keeps meaning what it
        meant at home. Booked to the company's tax payable account — the VAT is owed to the
        home authority, which collects it through the One-Stop Shop return. A rate row is
        never edited, so an existing tax is never rewritten.
        """
        Tax = get_model("Tax")
        Fk = get_model("FkTaxCompany")
        Account = get_model("Account")
        company_id = company.id
        with as_company(company_id):
            inclusive = await Tax.filter(
                applies_on__in=["Sale", "Both"], computation_method="Inclusive", rate__gt=0,
                eu_vat_rate__isnull=True,
            ).first()
        methods = ["Exclusive"] + (["Inclusive"] if inclusive is not None else [])
        account = await Account.resolve_role("tax_payable", company_id=company_id)
        rows = await cls.filter(Q(country__id__ne=company.country.id)).prefetch_related("country").all()
        created = 0
        with as_company(company_id):
            for row in rows:
                code = row.country.iso_alpha_2()
                for method in methods:
                    identifier = row.tax_identifier(method, company_id)
                    if await Tax.filter(identifier=identifier).first() is not None:
                        continue
                    name = f"OSS {code} {row.rate:g}%" + (" incl." if method == "Inclusive" else "")
                    tax = (await Tax.create(
                        identifier=identifier,
                        name=name,
                        rate=row.rate,
                        computation_method=method,
                        applies_on="Sale",
                        vat_category="Zero Rated" if not row.rate else "Standard Rate",
                        exemption_reason=(
                            t("Zero-rated in {country}.", country=row.country.name) if not row.rate else None
                        ),
                        eu_vat_rate=row.id,
                        distribution_lines=[["create", {
                            "account": account.id, "refund_account": account.id, "percentage": 100,
                        }]],
                    ))[0]
                    await Fk.create(tax=tax.id, company=company_id)
                    created += 1
        return created


class EuVatCategoryRate(Model):
    _verbose_name = "EU VAT Category Rate"
    _order_by = ["country ASC", "category ASC"]
    _name_field = "category"

    country = ManyToOne(
        "Country",
        related_name="eu_vat_category_rates",
        required=True,
        description="Country",
        on_delete="CASCADE",
        searchable=True,
    )
    category = Selection(
        choices=EU_VAT_CATEGORIES,
        required=True,
        description="Product Category",
    )
    tier = Selection(
        choices=EU_VAT_TIERS,
        required=True,
        description="Rate Tier",
    )
    notes = Text(
        description="Notes",
        hint="What the category covers in this country, and what it does not",
    )

    _unique_together = [("country", "category")]


class EuVatProductRate(Model):
    _verbose_name = "EU VAT Product Exception"
    _order_by = ["product ASC", "country ASC"]
    _name_field = "product"

    product = ManyToOne(
        "Product",
        related_name="eu_vat_exceptions",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    country = ManyToOne(
        "Country",
        related_name="eu_vat_product_rates",
        required=True,
        description="Country",
        filter="Q(groups__identifier='country_group_eu')",
        on_delete="CASCADE",
    )
    tier = Selection(
        choices=EU_VAT_TIERS,
        required=True,
        description="Rate Tier",
        hint="The tier this product is charged in this country, whatever its category says",
    )

    _unique_together = [("product", "country")]

    @Model.validate("country", "tier")
    async def validate_tier_exists(self):
        """A tier the country does not have would leave the product with no rate at all."""
        if not self.country_id or not self.tier:
            return
        if await get_model("EuVatRate").filter(country=self.country_id, tier=self.tier).first() is None:
            await self.fetch_related("country")
            raise ValidationError(t(
                "{country} has no {tier} rate.", country=self.country.name, tier=t(self.tier),
            ))
