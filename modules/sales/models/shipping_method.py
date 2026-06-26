from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ShippingMethod(Model):
    """Shipping/delivery methods for sales orders."""

    _verbose_name = "Shipping Method"
    _track = True

    # === Basic Info ===
    name = Char(
        max_length=255,
        required=True,
        description="Method Name",
    )
    active = Boolean(
        default=True,
        description="Active",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
        hint="Used to order shipping methods in selection lists",
    )

    # === Delivery Type ===
    delivery_type = Selection(
        choices=["Fixed Price", "Based on Weight", "Based on Order Total", "Based on Quantity", "Free Shipping"],
        default="Fixed Price",
        required=True,
        description="Delivery Type",
        hint="How the shipping cost is calculated",
    )

    # === Fixed Price ===
    fixed_price = Float(
        default=0.0,
        description="Fixed Price",
        hint="Shipping cost when using fixed price delivery type",
    )

    # === Free Shipping Threshold ===
    free_over = Float(
        default=0.0,
        description="Free Over",
        hint="Free shipping for orders above this amount (0 = disabled)",
    )

    # === Pricing Rules ===
    price_rules = OneToMany(
        "ShippingPriceRule",
        related_name="shipping_method",
        description="Price Rules",
        hint="Rules for weight/price/quantity-based shipping",
    )

    # === Restrictions ===
    countries = ManyToMany(
        "Country",
        related_name="shipping_methods",
        through="FkShippingMethodCountry",
        description="Countries",
        hint="Available countries (empty = all countries)",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="shipping_methods",
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )

    # === Product ===
    product = ManyToOne(
        "Product",
        related_name="shipping_methods",
        required=True,
        on_delete="RESTRICT",
        description="Shipping Product",
        hint="Service product used on sales order lines for this shipping method",
    )

    # === Carrier Info ===
    carrier_code = Char(
        max_length=50,
        description="Carrier Code",
        hint="External carrier identifier for integrations",
    )
    tracking_url_template = Char(
        max_length=500,
        description="Tracking URL Template",
        hint="URL template with {tracking_number} placeholder",
    )

    # =========================================================================
    # METHODS
    # =========================================================================

    async def get_shipping_price(self, order):
        """Calculate shipping price for a sales order.

        Args:
            order: SaleOrder instance to calculate shipping for

        Returns:
            float: Calculated shipping price
        """
        record = self

        # Free shipping
        if record.delivery_type == "Free Shipping":
            return 0.0

        # Check free over threshold
        if record.free_over > 0 and order.total >= record.free_over:
            return 0.0

        # Fixed price
        if record.delivery_type == "Fixed Price":
            return record.fixed_price

        # Load price rules
        await record.fetch_related("price_rules")
        rules = sorted(record.price_rules or [], key=lambda r: r.min_value)

        if not rules:
            return record.fixed_price

        # Calculate based on delivery type
        if record.delivery_type == "Based on Weight":
            # Sum weight from order lines
            await order.fetch_related("lines", "lines__product_variant")
            total_weight = 0.0
            for line in order.lines or []:
                if line.product_variant:
                    weight = line.product_variant.weight or 0
                    total_weight += weight * line.quantity
            return record._get_price_from_rules(rules, total_weight)

        elif record.delivery_type == "Based on Order Total":
            return record._get_price_from_rules(rules, order.subtotal)

        elif record.delivery_type == "Based on Quantity":
            await order.fetch_related("lines")
            total_qty = sum(line.quantity for line in (order.lines or []))
            return record._get_price_from_rules(rules, total_qty)

        return record.fixed_price

    def _get_price_from_rules(self, rules, value):
        """Find matching price rule for a value.

        Args:
            rules: Sorted list of price rules
            value: Value to match against rules

        Returns:
            float: Price from matching rule or 0
        """
        for rule in rules:
            if rule.min_value <= value <= (rule.max_value or float("inf")):
                if rule.price_type == "Fixed Amount":
                    return rule.price
                else:
                    return value * (rule.price / 100)

        # No matching rule - use last rule if value exceeds all
        if rules and value > rules[-1].min_value:
            last_rule = rules[-1]
            if last_rule.price_type == "Fixed Amount":
                return last_rule.price
            else:
                return value * (last_rule.price / 100)

        return 0.0

    @Model.method
    async def get_tracking_url(cls, records, tracking_number):
        """Generate tracking URL for a shipment.

        Args:
            tracking_number: The tracking number to insert

        Returns:
            str: Full tracking URL or None
        """
        record = records[0]
        if not record.tracking_url_template or not tracking_number:
            return None
        return record.tracking_url_template.replace("{tracking_number}", tracking_number)


class ShippingPriceRule(Model):
    """Price rules for weight/price/quantity-based shipping."""

    _verbose_name = "Shipping Price Rule"

    # === Parent Link ===
    shipping_method = ManyToOne(
        "ShippingMethod",
        related_name="price_rules",
        on_delete="CASCADE",
        required=True,
        description="Shipping Method",
    )

    # === Rule Conditions ===
    min_value = Float(
        default=0.0,
        required=True,
        description="Minimum Value",
        hint="Minimum weight/price/quantity for this rule",
    )
    max_value = Float(
        description="Maximum Value",
        hint="Maximum value (empty = unlimited)",
    )

    # === Pricing ===
    price_type = Selection(
        choices=["Fixed Amount", "Percentage"],
        default="Fixed Amount",
        required=True,
        description="Price Type",
    )
    price = Float(
        default=0.0,
        required=True,
        description="Price",
        hint="Fixed amount or percentage based on price type",
    )

    # === Display ===
    sequence = Integer(
        default=10,
        description="Sequence",
    )


class FkShippingMethodCountry(Model):
    """Junction table for shipping method countries."""

    _verbose_name = "Shipping Method Country"

    shipping_method = ManyToOne(
        "ShippingMethod",
        related_name="country_links",
        on_delete="CASCADE",
        required=True,
    )
    country = ManyToOne(
        "Country",
        related_name="shipping_method_links",
        on_delete="CASCADE",
        required=True,
    )
