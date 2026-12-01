# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.currency_convert import convert_currency
from fullfinity.engine.utils import round_float
from datetime import date


class FkPricelistCountryGroup(Model):
    """Junction table for Pricelist to CountryGroup many-to-many relationship."""

    _verbose_name = "Pricelist Country Group"

    pricelist = ManyToOne(
        "Pricelist",
        related_name="country_group_links",
        required=True,
        on_delete="CASCADE",
    )
    country_group = ManyToOne(
        "CountryGroup",
        related_name="pricelist_links",
        required=True,
        on_delete="CASCADE",
    )


class Pricelist(Model):
    _verbose_name = "Pricelist"
    _name_field = "name"
    _track = True
    _order_by = ["sequence ASC", "name ASC"]

    # === Identity ===
    name = Char(
        max_length=255,
        description="Pricelist Name",
        required=True,
    )
    active = Boolean(
        default=True,
        description="Active",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Currency ===
    currency = ManyToOne(
        "Currency",
        related_name="pricelists",
        required=True,
        description="Currency",
        on_delete="RESTRICT",
        # Resolved at form-open so a new pricelist shows its currency immediately rather than
        # as a required blank. It is a create-time default on a persistent record, so a
        # deliberate change to another currency simply persists.
        default=lambda self: self._default_currency(),
    )

    async def _default_currency(self):
        """The company's currency, falling back to any (a pricelist in a currency the
        install does not have is not a useful default, but neither is refusing to open)."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            if company.currency:
                return company.currency
        return await get_model("Currency").filter().first()

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="pricelists",
        description="Company",
        on_delete="CASCADE",
        hint="Leave blank to make this pricelist available to every company",
    )
    # NO default. A blank company means "available to every company", and that is exactly
    # what the shipped `default_pricelist` in data/data.yaml is meant to be — it declares
    # no company on purpose. A `default=get_user_company` here silently overrode that,
    # stamping the seed with whichever company installed the module, so the install ended
    # up with NO global pricelist and a second company had none at all. Since
    # `SaleOrder.pricelist` is required, that company could not create an order unless
    # something quietly handed it another company's pricelist — which is precisely what
    # `get_default_pricelist` used to do, at that company's prices.

    # === Price Rules ===
    items = OneToMany(
        "PricelistItem",
        related_name="pricelist",
        description="Price Rules",
        clone=True,
    )

    # === Restrictions ===
    country_groups = ManyToMany(
        "CountryGroup",
        through="FkPricelistCountryGroup",
        related_name="pricelists",
        description="Country Groups",
        hint="Only customers in one of these country groups get this pricelist automatically — as the default on a new quote, or as a choice in the online store. A pricelist set on a customer, or picked on an order by hand, still applies. Leave blank for every country.",
    )

    async def allows_country(self, country) -> bool:
        """May this pricelist be picked automatically for a customer in `country`?

        No country groups means every country. A restricted list is withheld from a
        customer whose country is unknown — offering it would price someone on a market
        they may not be in. The storefront's selector and a quote's default both ask this.
        """
        await self.fetch_related("country_groups", "country_groups__countries")
        groups = self.country_groups or []
        if not groups:
            return True
        if country is None:
            return False
        country_id = country if isinstance(country, int) else country.id
        return any(any(c.id == country_id for c in (group.countries or [])) for group in groups)

    async def get_display_name(self):
        for record in self:
            await record.fetch_related("currency")
            currency_name = record.currency.name if record.currency else ""
            if currency_name:
                record.display_name = f"{record.name} ({currency_name})"
            else:
                record.display_name = record.name or str(record.id)

    # =========================================================================
    # CURRENCY
    # =========================================================================

    async def convert_from(
        self, amount: float, from_currency_id, company_id=None, as_of_date=None, required_rate: bool = True
    ) -> float:
        """`amount`, expressed in this pricelist's currency.

        A pricelist DENOMINATES the prices it produces: everything downstream — the order's
        currency, its lines, its totals, the invoice — reads whatever comes out of here as a
        figure in `self.currency`. A price the pricelist AUTHORS (a Fixed Price rule) is
        already in that currency and must never come through here. A price it DERIVES from
        the product — the no-rule fallback, a percentage off the list price, a formula over
        `list_price`/`cost` — starts life in the product's own currency, and pairing the two
        unconverted is how a euro pricelist quoted sterling list prices with a euro sign in
        front: the same numbers, now asserting a different amount, and the order total, the
        taxes and the invoice all inherit it.

        A missing rate RAISES by default, through the converter, which names the currency and
        where to add one. That is the right posture for the caller this exists for — a
        document being quoted, which becomes booked money — where an unconverted number is
        the failure being removed, not an acceptable degradation.

        `required_rate=False` is for a DISPLAY surface, and the storefront is the one that
        asks: a shop page renders for the public, and one unconfigured currency must not take
        the whole page down with it. Those callers get the amount unconverted, which is the
        same thing they showed before any of this existed.

        A database with no rate machinery at all (invoicing absent, so nothing is
        multi-currency) degrades the same way whatever the caller asked: the converter is
        unregistered, the seam answers None, and the amount stands as it is.
        """
        await self.fetch_related("currency")
        if not self.currency or not from_currency_id or from_currency_id == self.currency.id:
            return amount
        if company_id is None:
            env = env_ctx.get()
            company_id = self.company_id or env.company_id
        converted = await convert_currency(
            amount, from_currency_id, self.currency.id, company_id, as_of_date, required=required_rate
        )
        return amount if converted is None else float(converted)

    # =========================================================================
    # PRICE COMPUTATION
    # =========================================================================

    async def get_product_price(
        self,
        product_variant,
        quantity: float = 1.0,
        as_of_date: date = None,
        contact=None,
        uom=None,
        list_price: float = None,
        company_id: int = None,
        required_rate: bool = True,
    ) -> float:
        """
        Get the price for a product from this pricelist.

        Args:
            product_variant: The ProductVariant to get price for
            quantity: The quantity being ordered
            as_of_date: The date to check price validity (defaults to today)
            contact: The customer (for customer-specific rules)
            list_price: The variant's list price, when the caller already knows it.
                Every Discount/Formula rule derives from the list price, which is normally
                read off the variant. A configurator pricing a combination that has no
                variant row yet has no row to read it from — it passes the combination's
                list price instead (Product.list_price_for_combination), so a preview and
                the eventual save agree. Omit it and the variant is asked, as before.
                Like the variant's own list price, it is read in the PRODUCT's currency
                and converted here — pass the figure as authored, not pre-converted.
            company_id: The company whose exchange rates price a cross-currency product
                (a document passes its own company). Defaults to this pricelist's, else
                the company being acted for.
            required_rate: Whether a missing exchange rate is an error. True (the default)
                for a document being quoted; False for a display surface that must render
                rather than raise — see `convert_from`.

        Returns:
            The computed price after applying all matching rules, in this pricelist's
            currency.
        """
        if as_of_date is None:
            as_of_date = await company_today()

        # is_applicable reads each item's product/variant/category target and its UoM
        # (+ that UoM's category, for the same-category conversion check), so all four
        # must be prefetched here — the items are loaded fresh (e.g. on a sale line
        # quantity change) with none of these relations fetched.
        await self.fetch_related(
            "items",
            "items__product",
            "items__product_variant",
            "items__category",
            "items__product_uom",
            "items__product_uom__category",
            "currency",
        )
        await product_variant.fetch_related(
            "product", "product__category", "product__uom", "product__uom__category"
        )

        product = product_variant.product
        category = product.category if product else None

        # If no explicit UoM requested, use the product's base UoM (no conversion)
        if uom is None and product:
            uom = product.uom
        if uom is not None:
            await uom.fetch_related("category")

        # Find matching rules, sorted by priority (sequence, min_quantity desc)
        matching_rules = []
        for item in self.items or []:
            if await item.is_applicable(product_variant, product, category, quantity, as_of_date, uom=uom):
                matching_rules.append(item)

        # Sort by specificity: Variant > Product > Category > All Products
        # Then by sequence, then by min_quantity (higher first)
        def rule_priority(rule):
            specificity = {
                "Variant": 0,
                "Product": 1,
                "Product Category": 2,
                "All Products": 3,
            }
            return (
                specificity.get(rule.applied_on, 3),
                rule.sequence or 10,
                -rule.min_quantity,
            )

        matching_rules.sort(key=rule_priority)

        # Apply the first (highest priority) matching rule
        if matching_rules:
            rule = matching_rules[0]
            return await rule.calculate_price(
                product_variant, quantity, self, uom=uom, list_price=list_price,
                as_of_date=as_of_date, company_id=company_id, required_rate=required_rate,
            )

        # No matching rule: the product's own sale price, converted by UoM and INTO this
        # pricelist's currency. The conversion is what makes an unruled pricelist honest —
        # without it a euro list handed back the sterling list price unchanged and every
        # caller read it as euros (see convert_from).
        base_price = list_price if list_price is not None else await product_variant.get_sale_price()
        if uom and product and product.uom and uom.id != product.uom.id:
            product_factor = product.uom.factor or 1.0
            line_factor = uom.factor or 1.0
            base_price = base_price * (line_factor / product_factor)
        base_price = await self.convert_from(
            base_price, product.currency_id if product else None, company_id, as_of_date,
            required_rate=required_rate,
        )
        return round_float(base_price, rounding=(self.currency.rounding or 0.01) if self.currency else 0.01)

    async def get_products_price(
        self,
        product_variants: list,
        quantity: float = 1.0,
        as_of_date: date = None,
        contact=None,
    ) -> dict:
        """
        Get prices for multiple products at once.

        Args:
            product_variants: List of ProductVariant instances
            quantity: The quantity being ordered
            as_of_date: The date to check price validity
            contact: The customer

        Returns:
            Dict mapping product_variant.id to price
        """
        result = {}
        for variant in product_variants:
            price = await self.get_product_price(variant, quantity, as_of_date, contact)
            result[variant.id] = price
        return result

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("items")
    async def quantity_break_thresholds(self):
        """The quantities at which ANY rule on this pricelist could change a price.

        For a surface that must price without a server — the till, which downloads a
        catalogue and then rings sales offline. It cannot run the rule engine: a rule
        carries scope, a UoM and its category, a date window, a sequence, and one of
        Fixed Price / Discount / Formula, where a formula is an arbitrary expression that
        can chain off another pricelist. Reimplementing that anywhere else is how the two
        implementations start disagreeing about money.

        So the caller prices HERE, once per threshold, and ships the answers. This returns
        only the thresholds; over-collecting is safe, because a threshold that does not
        actually move a given product's price yields the same figure and the caller drops
        it.
        """
        await self.fetch_related("items")
        thresholds = {
            float(item.min_quantity)
            for item in (self.items or [])
            if item.min_quantity and item.min_quantity > 1
        }
        return sorted(thresholds)

    async def next_price_change(self, as_of=None):
        """The next date on which a rule starts or stops applying, or None.

        A cached price is a snapshot. A dated rule flipping overnight leaves a till that
        has not reconnected charging yesterday's prices with nothing to say it is wrong —
        so the snapshot travels with the date it goes stale.
        """
        as_of = as_of or await company_today()
        await self.fetch_related("items")
        upcoming = [
            boundary
            for item in (self.items or [])
            for boundary in (item.date_start, item.date_end)
            if boundary and boundary > as_of
        ]
        return min(upcoming) if upcoming else None

    async def validate_items(self):
        """Validate that all items have the same currency."""
        await self.fetch_related("items", "currency")
        # Items use the pricelist's currency, no validation needed
        pass
