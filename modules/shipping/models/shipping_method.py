# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in


class ShippingMethod(Model):
    """Shipping/delivery method catalog — carriers, price rules, tracking.

    This is a pure catalog. Pricing is computed from physical inputs
    (weight/subtotal/quantity) via `compute_shipping_price`, with no
    dependency on any order model — the sale_shipping / ecommerce_shipping
    bridges gather those inputs from an order and call this method.
    """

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
    fixed_price = Monetary(
        default=0.0,
        currency_field="currency",
        description="Fixed Price",
        hint="Shipping cost when using fixed price delivery type. An order in another currency is charged its equivalent at the order's date.",
    )

    # === Free Shipping Threshold ===
    free_over = Monetary(
        default=0.0,
        currency_field="currency",
        description="Free Over",
        hint="Free shipping for orders above this amount (0 = disabled). An order in another currency is compared at its equivalent.",
    )

    # === Pricing Rules ===
    price_rules = OneToMany(
        "ShippingPriceRule",
        related_name="shipping_method",
        description="Price Rules",
        hint="Rules for weight/price/quantity-based shipping",
        clone=True,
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
    # The currency the method's prices are is written in: its company's, or — a method shared
    # by the group — the currency of the company reading it.
    currency = ManyToOne(
        "Currency",
        related_name="shipping_methods_currency",
        description="Currency",
        calculate="compute_currency",
        store=False,
        on_delete="SET NULL",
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
    # Which carrier a method ships with is the `shipping_integration` relation the
    # shipping_carrier module adds, and which service level is `carrier_service`.
    # A free-text code alongside those was read by nothing and asked the user to
    # restate what the relations already say.
    tracking_url_template = Char(
        max_length=500,
        description="Tracking URL Template",
        hint="URL template with {tracking_number} placeholder",
    )

    @Model.calculate("company")
    async def compute_currency(self):
        await assign_company_currency(self)

    # =========================================================================
    # METHODS
    # =========================================================================

    async def compute_shipping_price(
        self, *, currency, company_id, date=None, subtotal=0.0, total=0.0, weight=0.0, quantity=0.0
    ):
        """What this method charges a shipment, in `currency`.

        Pure with respect to any order model — the calling bridge gathers the inputs (order
        total, taxable subtotal, summed line weight/quantity) and passes them in.

        The method's amounts — its fixed price, its free-over threshold, its rules' bands and
        prices — are written in the method's own currency (`_own_currency`). An order is in
        its own, so its money crosses over here and only here: the subtotal and total are put
        in the method's currency to be compared and priced, and the price is put back in the
        order's. A $10 fee on a euro order is €9.20, not €10. `currency` and `company_id` are
        keyword-only and required so a caller cannot price without saying whose money it is.

        Args:
            currency: The currency `subtotal`/`total` are in, and the answer is given in.
            company_id: The company the order belongs to — whose currency a shared method
                is written in, and whose rates convert.
            date: The day the rates are read on (the order's date); today when omitted.
            subtotal: Order subtotal (untaxed) — used by "Based on Order Total".
            total: Order total — used for the free-over threshold.
            weight: Total shipped weight — used by "Based on Weight".
            quantity: Total shipped quantity — used by "Based on Quantity".
        """
        own = await self._own_currency(company_id)
        total_own = await amount_in(total, currency, own, company_id, date)
        if self._is_free_at(total_own):
            return 0.0
        inputs = {
            "subtotal": await amount_in(subtotal, currency, own, company_id, date),
            "weight": weight,
            "quantity": quantity,
        }
        price = await self._price_in_own_currency(inputs)
        return await amount_in(price, own, currency, company_id, date)

    async def is_free_for(self, total, *, currency, company_id, date=None):
        """Does an order totalling `total` (in `currency`) pass this method's free-over
        threshold? The one answer for every price this method is given — a live carrier
        quote is waived by it exactly as a static price is."""
        own = await self._own_currency(company_id)
        return self._is_free_at(await amount_in(total, currency, own, company_id, date))

    async def can_price(
        self, *, currency, company_id, date=None, subtotal=0.0, total=0.0, weight=0.0, quantity=0.0
    ):
        """Can this method price an order with these inputs? A rule-based method can only
        when one of its bands contains the order's value — the same band lookup the price
        uses, with the order's money put in the method's currency first, so checkout offers
        a method exactly when it can price the order."""
        key = self._RULE_INPUT.get(self.delivery_type)
        if key is None:
            return True
        await self.fetch_related("price_rules")
        rules = self.price_rules or []
        if not rules:
            return False
        value = weight if key == "weight" else quantity
        if key == "subtotal":
            value = await amount_in(subtotal, currency, await self._own_currency(company_id), company_id, date)
        return self._rule_for(rules, value or 0.0) is not None

    # Which input a rule-based delivery type bands on.
    _RULE_INPUT = {
        "Based on Weight": "weight",
        "Based on Order Total": "subtotal",
        "Based on Quantity": "quantity",
    }

    async def _own_currency(self, company_id):
        """The currency this method's amounts are written in: its company's, or — a method
        shared by the group — the currency of the company whose order it is pricing.

        Not the calculated `currency` field: that answers for the company READING the
        method (what its form shows), and an order is priced for the company it belongs to,
        which need not be the one the user has selected."""
        company = self.company_id or company_id
        if not company:
            await self.fetch_related("currency")
            return self.currency
        found = await get_model("Company").filter(id=company).prefetch_related("currency").first()
        return found.currency if found else None

    def _is_free_at(self, total):
        """`total` — already in this method's currency — passes the free-over threshold."""
        return self.free_over > 0 and total >= self.free_over

    async def _price_in_own_currency(self, inputs):
        """The price, in this method's currency, for inputs whose money is in it too."""
        record = self

        if record.delivery_type == "Free Shipping":
            return 0.0

        if record.delivery_type == "Fixed Price":
            return record.fixed_price

        # Every other type prices off its rules. `fixed_price` is NOT a fallback here:
        # it is only editable for the Fixed Price type, so reading it for a rule-based
        # method would charge a number the form never showed whoever configured it.
        key = self._RULE_INPUT.get(record.delivery_type)
        if key is None:
            return 0.0
        await record.fetch_related("price_rules")
        rules = sorted(record.price_rules or [], key=lambda r: r.min_value)
        if not rules:
            return 0.0
        return record._get_price_from_rules(rules, inputs[key])

    def _rule_for(self, rules, value):
        """The price rule whose band contains ``value``, or None when no band does.

        The one answer to "can this method price this order" — the price below and
        checkout's eligibility (`ecommerce_shipping`) both read it, so a method is never
        offered on an order it would price differently from how it was offered. A band with
        no Maximum Value has no upper limit; a Maximum of 0 is a real ceiling of 0 (blank
        and zero are different answers — the field is nullable for exactly this).
        """
        for rule in sorted(rules, key=lambda r: r.min_value):
            if rule.min_value <= value and (rule.max_value is None or value <= rule.max_value):
                return rule
        return None

    def _get_price_from_rules(self, rules, value):
        """Price ``value`` by the rule whose band contains it; 0 when none does.

        There is no "charge the last band's price above the last band" fallback: a value
        past every band is outside what the merchant priced, and checkout does not offer
        the method for it. To price "and above", leave the last band's Maximum blank.
        """
        rule = self._rule_for(rules, value)
        if rule is None:
            return 0.0
        if rule.price_type == "Fixed Amount":
            return rule.price
        return value * (rule.price / 100)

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
    _name_field = "shipping_method"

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
        nullable=True,
        description="Maximum Value",
        hint="Leave blank for no upper limit. 0 is a real maximum of zero.",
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
