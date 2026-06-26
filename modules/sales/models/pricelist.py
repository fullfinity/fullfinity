from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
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
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="pricelists",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    # === Price Rules ===
    items = OneToMany(
        "PricelistItem",
        related_name="pricelist",
        description="Price Rules",
    )

    # === Restrictions ===
    country_groups = ManyToMany(
        "CountryGroup",
        through="FkPricelistCountryGroup",
        related_name="pricelists",
        description="Country Groups",
        hint="Limit pricelist to customers in these country groups",
    )

    async def get_display_name(self):
        await self.fetch_related("currency")
        currency_name = self.currency.name if self.currency else ""
        if currency_name:
            self.display_name = f"{self.name} ({currency_name})"
        else:
            self.display_name = self.name or str(self.id)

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
    ) -> float:
        """
        Get the price for a product from this pricelist.

        Args:
            product_variant: The ProductVariant to get price for
            quantity: The quantity being ordered
            as_of_date: The date to check price validity (defaults to today)
            contact: The customer (for customer-specific rules)

        Returns:
            The computed price after applying all matching rules
        """
        if as_of_date is None:
            as_of_date = date.today()

        await self.fetch_related("items", "items__product_uom", "currency")
        await product_variant.fetch_related("product", "product__category", "product__uom")

        product = product_variant.product
        category = product.category if product else None

        # If no explicit UoM requested, use the product's base UoM (no conversion)
        if uom is None and product:
            uom = product.uom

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
                -(rule.min_quantity or 0),
            )

        matching_rules.sort(key=rule_priority)

        # Apply the first (highest priority) matching rule
        if matching_rules:
            rule = matching_rules[0]
            return await rule.calculate_price(product_variant, quantity, self, uom=uom)

        # No matching rule, return default sale price and convert by UoM
        base_price = await product_variant.get_sale_price()
        if uom and product and product.uom and uom.id != product.uom.id:
            product_factor = product.uom.factor or 1.0
            line_factor = uom.factor or 1.0
            base_price = base_price * (line_factor / product_factor)
        return base_price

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
    async def validate_items(self):
        """Validate that all items have the same currency."""
        await self.fetch_related("items", "currency")
        # Items use the pricelist's currency, no validation needed
        pass
