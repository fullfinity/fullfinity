from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import ValidationError
from fullfinity.engine.utils import round_float
from datetime import date


class PricelistItem(Model):
    _verbose_name = "Pricelist Rule"
    _name_field = "description"
    _order_by = ["sequence ASC", "min_quantity DESC"]

    # === Parent ===
    pricelist = ManyToOne(
        "Pricelist",
        related_name="items",
        required=True,
        description="Pricelist",
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Applied To ===
    applied_on = Selection(
        choices=["All Products", "Product Category", "Product", "Variant"],
        default="All Products",
        description="Apply On",
        required=True,
    )
    product = ManyToOne(
        "Product",
        related_name="pricelist_items",
        description="Product",
        on_delete="CASCADE",
        hint="Required when Apply On is 'Product'",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="pricelist_items",
        description="Product Variant",
        on_delete="CASCADE",
        hint="Required when Apply On is 'Variant'",
    )
    category = ManyToOne(
        "ProductCategory",
        related_name="pricelist_items",
        description="Product Category",
        on_delete="CASCADE",
        hint="Required when Apply On is 'Product Category'",
    )

    # === Conditions ===
    min_quantity = Float(
        default=0.0,
        description="Min. Quantity",
        hint="Minimum quantity to apply this rule",
    )
    product_uom = ManyToOne(
        "UoM",
        related_name="pricelist_items",
        description="Unit of Measure",
        on_delete="SET NULL",
        hint="UoM for the price and min. quantity. Defaults to the product's UoM.",
    )
    date_start = Date(
        description="Start Date",
        hint="Rule is valid from this date",
    )
    date_end = Date(
        description="End Date",
        hint="Rule is valid until this date",
    )

    # === Pricing ===
    rule_type = Selection(
        choices=["Fixed Price", "Discount", "Formula"],
        default="Fixed Price",
        description="Rule Type",
        required=True,
    )

    # Fixed price
    fixed_price = Monetary(
        description="Fixed Price",
        currency_field="currency",
        hint="The specific price to charge",
    )

    # Discount
    discount_pct = Float(
        description="Discount %",
        hint="Percentage discount from sale price",
    )

    # Formula-based pricing
    base = Selection(
        choices=["List Price", "Cost Price", "Other Pricelist"],
        default="List Price",
        description="Based on",
        hint="Base price to apply the formula to",
    )
    base_pricelist = ManyToOne(
        "Pricelist",
        related_name="based_items",
        description="Other Pricelist",
        on_delete="SET NULL",
        hint="Pricelist to get base price from",
    )
    formula_discount_pct = Float(
        description="Discount %",
        default=0.0,
        hint="Percentage discount to apply to the base price",
    )
    surcharge = Monetary(
        description="Surcharge",
        currency_field="currency",
        hint="Fixed amount to add to the price",
    )
    rounding = Float(
        description="Rounding",
        hint="Round price to nearest value (e.g., 0.99 for psychological pricing)",
    )
    min_margin = Monetary(
        description="Min. Margin",
        currency_field="currency",
        hint="Minimum margin over cost price",
    )
    max_margin = Monetary(
        description="Max. Margin",
        currency_field="currency",
        hint="Maximum margin over cost price",
    )

    # === Computed ===
    description = Char(
        max_length=255,
        description="Description",
        calculate="calc_description",
        store=True,
    )

    # === Related ===
    currency = ManyToOne(
        "Currency",
        related_name="pricelist_items",
        description="Currency",
        related_field="pricelist__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate(
        "rule_type",
        "fixed_price",
        "discount_pct",
        "base",
        "formula_discount_pct",
        "surcharge",
        "applied_on",
        "product",
        "product_variant",
        "category",
        "product_uom",
    )
    async def calc_description(self):
        """Build a human-readable summary of the rule."""
        for record in self:
            # UoM suffix
            uom_suffix = ""
            if record.product_uom:
                await record.fetch_related("product_uom")
                if record.product_uom.name:
                    uom_suffix = f" per {record.product_uom.name}"

            # Pricing part
            if record.rule_type == "Fixed Price":
                pricing = f"Fixed Price: {record.fixed_price or 0:.2f}{uom_suffix}"
            elif record.rule_type == "Discount":
                pricing = f"{record.discount_pct or 0}% Discount"
            elif record.rule_type == "Formula":
                parts = []
                if record.formula_discount_pct:
                    parts.append(f"{record.formula_discount_pct}% off {record.base or 'List Price'}")
                else:
                    parts.append(f"Based on {record.base or 'List Price'}")
                if record.surcharge:
                    parts.append(f"+ {record.surcharge:.2f} surcharge")
                pricing = "Formula: " + " ".join(parts)
            else:
                pricing = "No rule type"

            # Scope part
            if record.applied_on == "Product" and record.product:
                await record.fetch_related("product")
                scope = f" on {record.product.name}"
            elif record.applied_on == "Variant" and record.product_variant:
                await record.fetch_related("product_variant")
                scope = f" on {record.product_variant.name}"
            elif record.applied_on == "Product Category" and record.category:
                await record.fetch_related("category")
                scope = f" on {record.category.name}"
            else:
                scope = ""

            record.description = pricing + scope

    # =========================================================================
    # APPLICABILITY CHECK
    # =========================================================================

    async def is_applicable(
        self,
        product_variant,
        product,
        category,
        quantity: float,
        as_of_date: date,
        uom=None,
    ) -> bool:
        """Check if this rule applies to the given product/quantity/date."""
        # Check date validity
        if self.date_start and as_of_date < self.date_start:
            return False
        if self.date_end and as_of_date > self.date_end:
            return False

        # Check minimum quantity (convert to item's UoM if needed)
        if self.min_quantity:
            check_qty = quantity
            if self.product_uom and uom and self.product_uom.id != uom.id:
                # Convert requested qty from line UoM to item's UoM
                item_factor = self.product_uom.factor or 1.0
                requested_factor = uom.factor or 1.0
                check_qty = quantity * (requested_factor / item_factor)
            if check_qty < self.min_quantity:
                return False

        # Check product matching based on applied_on
        if self.applied_on == "Variant":
            if not self.product_variant:
                return False
            return product_variant and product_variant.id == self.product_variant.id

        elif self.applied_on == "Product":
            if not self.product:
                return False
            return product and product.id == self.product.id

        elif self.applied_on == "Product Category":
            if not self.category:
                return False
            if category:
                return await self._category_matches(category)
            return False

        else:  # All Products
            return True

    async def _category_matches(self, category) -> bool:
        """Check if category matches this rule's category (including parents)."""
        if not self.category:
            return False

        current = category
        while current:
            if current.id == self.category.id:
                return True
            await current.fetch_related("parent")
            current = current.parent

        return False

    # =========================================================================
    # PRICE COMPUTATION
    # =========================================================================

    async def calculate_price(
        self,
        product_variant,
        quantity: float,
        pricelist: "Pricelist",
        uom=None,
    ) -> float:
        """Calculate the price according to this rule.

        If this rule has a product_uom set and the requested uom differs,
        the price is converted using UoM factors.
        """
        await self.fetch_related("pricelist", "pricelist__currency", "base_pricelist", "product_uom")

        currency_rounding = 0.01
        if pricelist and pricelist.currency:
            currency_rounding = pricelist.currency.rounding or 0.01

        # Fixed price
        if self.rule_type == "Fixed Price":
            price = self.fixed_price or 0.0
            price = self._convert_price_by_uom(price, uom)
            return round_float(price, rounding=currency_rounding)

        # Get base price (always in product's base UoM)
        base_price = await self._get_base_price(product_variant, quantity, pricelist)

        # Discount
        if self.rule_type == "Discount":
            discount = self.discount_pct or 0.0
            price = base_price * (1 - discount / 100)
            price = self._convert_price_by_uom(price, uom)
            return round_float(price, rounding=currency_rounding)

        # Formula
        if self.rule_type == "Formula":
            price = base_price

            # Apply percentage discount
            if self.formula_discount_pct:
                price = price * (1 - self.formula_discount_pct / 100)

            # Apply surcharge
            if self.surcharge:
                price = price + self.surcharge

            # Apply margin constraints
            cost_price = await self._get_cost_price(product_variant)
            if cost_price:
                margin = price - cost_price

                if self.min_margin and margin < self.min_margin:
                    price = cost_price + self.min_margin

                if self.max_margin and margin > self.max_margin:
                    price = cost_price + self.max_margin

            # Apply rounding
            if self.rounding:
                price = self._apply_rounding(price, self.rounding)

            price = self._convert_price_by_uom(price, uom)
            return round_float(price, rounding=currency_rounding)

        price = self._convert_price_by_uom(base_price, uom)
        return round_float(price, rounding=currency_rounding)

    def _convert_price_by_uom(self, price: float, uom=None) -> float:
        """Convert price from this rule's UoM to the requested UoM.

        If this rule has product_uom set and it differs from the requested uom,
        scale the price by the ratio of UoM factors.

        Example: price=$10/Unit (factor=1), requested=Dozen (factor=12)
                 → $10 * (12/1) = $120/Dozen
        """
        if not self.product_uom or not uom or self.product_uom.id == uom.id:
            return price
        item_factor = self.product_uom.factor or 1.0
        requested_factor = uom.factor or 1.0
        return price * (requested_factor / item_factor)

    async def _get_base_price(
        self,
        product_variant,
        quantity: float,
        pricelist: "Pricelist",
    ) -> float:
        """Get the base price based on the 'base' field."""
        await product_variant.fetch_related("product")

        if self.base == "Cost Price":
            return await self._get_cost_price(product_variant)

        elif self.base == "Other Pricelist":
            if self.base_pricelist:
                return await self.base_pricelist.get_product_price(
                    product_variant,
                    quantity=quantity,
                )
            # Fall back to list price
            return await self._get_list_price(product_variant)

        else:  # List Price (default)
            return await self._get_list_price(product_variant)

    async def _get_list_price(self, product_variant) -> float:
        """Get the product's list/sale price."""
        return await product_variant.get_sale_price()

    async def _get_cost_price(self, product_variant) -> float:
        """Get the product's cost price."""
        return await product_variant.get_cost_price()

    def _apply_rounding(self, price: float, rounding_val: float) -> float:
        """
        Apply psychological rounding to price.

        E.g., rounding=0.99 rounds 10.50 to 10.99
        """
        if not rounding_val or rounding_val <= 0:
            return price

        # Get the integer part and the rounding target
        int_part = int(price)
        decimal_target = rounding_val

        # Round to nearest target
        if price - int_part < decimal_target:
            return int_part + decimal_target
        else:
            return int_part + 1 + decimal_target

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("applied_on")
    async def on_applied_on_change(self):
        """Clear irrelevant fields when applied_on changes."""
        if self.applied_on == "All Products":
            self.product = None
            self.product_variant = None
            self.category = None
        elif self.applied_on == "Product Category":
            self.product = None
            self.product_variant = None
        elif self.applied_on == "Product":
            self.product_variant = None
            self.category = None
        elif self.applied_on == "Variant":
            self.product = None
            self.category = None

    @Model.ui_effect("rule_type")
    async def on_rule_type_change(self):
        """Clear irrelevant fields when rule_type changes."""
        if self.rule_type == "Fixed Price":
            self.discount_pct = None
            self.base = "List Price"
            self.formula_discount_pct = 0.0
            self.surcharge = None
        elif self.rule_type == "Discount":
            self.fixed_price = None
            self.base = "List Price"
            self.formula_discount_pct = 0.0
            self.surcharge = None
        # Formula keeps all fields

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("applied_on", "product", "product_variant", "category")
    def validate_applied_on(self):
        """Ensure the required field is set based on applied_on."""
        if self.applied_on == "Product" and not self.product:
            raise ValidationError("Product is required when Apply On is 'Product'.")
        if self.applied_on == "Variant" and not self.product_variant:
            raise ValidationError("Product Variant is required when Apply On is 'Variant'.")
        if self.applied_on == "Product Category" and not self.category:
            raise ValidationError("Product Category is required when Apply On is 'Product Category'.")

    @Model.validate("rule_type", "fixed_price", "discount_pct")
    def validate_rule_type(self):
        """Ensure required price fields are set."""
        if self.rule_type == "Fixed Price" and not self.fixed_price:
            raise ValidationError("Fixed Price is required when Rule Type is 'Fixed Price'.")
        if self.rule_type == "Discount" and self.discount_pct is None:
            raise ValidationError("Discount % is required when Rule Type is 'Discount'.")

    @Model.validate("date_start", "date_end")
    def validate_dates(self):
        """Ensure date_end is after date_start."""
        if self.date_start and self.date_end and self.date_end < self.date_start:
            raise ValidationError("End Date must be after Start Date.")
