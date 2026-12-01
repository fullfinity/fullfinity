# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import ValidationError
from fullfinity.engine.safe_eval import extract_names, _DEFAULT_FUNCTIONS
from fullfinity.engine.utils import round_float
from datetime import date

# Variables always available to a Formula rule's expression. `base` is added only
# when the rule derives from another pricelist (see PricelistItem.base_pricelist).
FORMULA_VARS = {"list_price", "cost", "qty"}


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
        precision="product_uom__rounding",
        suffix_field="product_uom",
    )
    # Surfaced for the unit scope below to compare against — a Q reaches two relations deep
    # from the record, and the category sits three away through the product.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="pricelist_items_product_uom_cat",
        description="Product UoM Category",
        related_field="product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    product_uom = ManyToOne(
        "UoM",
        related_name="pricelist_items",
        description="Unit of Measure",
        on_delete="SET NULL",
        hint="UoM for the price and min. quantity. Defaults to the product's UoM.",
        # Units the product is measured in. A rule that targets a whole category, or every
        # product, has no product to take a category from — the condition then has no
        # subject and drops, leaving the full list rather than an empty picker.
        filter="Q(category=product_uom_category)",
        # The targeted product's own unit — see `compute_product_uom`.
        calculate="compute_product_uom",
        store=True,
        readonly=False,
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
    base_pricelist = ManyToOne(
        "Pricelist",
        related_name="based_items",
        description="Derive From Pricelist",
        on_delete="SET NULL",
        hint="Optional — exposes that pricelist's price to the formula as `base`",
    )
    formula = Text(
        description="Formula",
        hint=(
            "Expression over base, list_price, cost, qty — e.g. "
            "max(cost * 1.3, list_price * 0.8). Helpers: min, max, abs, round."
        ),
    )
    rounding = Float(
        description="Rounding",
        hint="Round price to nearest value (e.g., 0.99 for psychological pricing)",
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
        "formula",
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
                if record.product_uom.name:
                    uom_suffix = f" per {record.product_uom.name}"

            # Pricing part
            if record.rule_type == "Fixed Price":
                pricing = f"Fixed Price: {record.fixed_price:.2f}{uom_suffix}"
            elif record.rule_type == "Discount":
                pricing = f"{record.discount_pct}% Discount"
            elif record.rule_type == "Formula":
                pricing = f"Formula: {record.formula or '—'}"
            else:
                pricing = "No rule type"

            # Scope part
            if record.applied_on == "Product" and record.product:
                scope = f" on {record.product.name}"
            elif record.applied_on == "Variant" and record.product_variant:
                scope = f" on {record.product_variant.name}"
            elif record.applied_on == "Product Category" and record.category:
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
            if (
                self.product_uom
                and uom
                and self.product_uom.id != uom.id
                and self._uom_same_category(uom)
            ):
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
        list_price: float = None,
        as_of_date=None,
        company_id: int = None,
        required_rate: bool = True,
    ) -> float:
        """Calculate the price according to this rule, in the pricelist's currency.

        UoM handling depends on the rule type. A Fixed Price is quoted per this rule's
        `product_uom`, so it converts by product_uom. Discount/Formula prices derive
        from list_price/cost, which are quoted per the product's OWN unit, so they
        convert against the product's base unit instead.

        Currency splits the same way, and for the same reason. A **Fixed Price is
        authored** on this rule, in the pricelist's own currency — nothing to convert.
        Everything else is **derived from the product**: `list_price` and `cost` are
        Monetary fields denominated in the product's currency, so they are converted into
        the pricelist's before the rule's arithmetic runs. Converting first (rather than
        the result afterwards) is what makes a rule mean what it reads: 10% off a euro
        list price, and `rounding` — a psychological ending like .99 — applied to the
        figure the customer is actually quoted.
        """
        await self.fetch_related(
            "pricelist", "pricelist__currency", "base_pricelist", "product_uom", "product_uom__category"
        )
        if uom is not None:
            await uom.fetch_related("category")

        currency_rounding = 0.01
        if pricelist and pricelist.currency:
            currency_rounding = pricelist.currency.rounding or 0.01

        # Fixed price — authored in the pricelist's currency, so no conversion.
        if self.rule_type == "Fixed Price":
            price = self.fixed_price
            price = self._convert_price_by_uom(price, uom)
            return round_float(price, rounding=currency_rounding)

        await product_variant.fetch_related("product", "product__uom")
        product = product_variant.product
        # A caller pricing a combination with no variant row supplies the list price itself;
        # there is no row to read it off. See Pricelist.get_product_price.
        if list_price is None:
            list_price = await self._get_list_price(product_variant)
        product_currency_id = product.currency_id if product else None
        list_price = await pricelist.convert_from(
            list_price, product_currency_id, company_id, as_of_date, required_rate=required_rate
        )

        # Discount — a straight percentage off the list price. list_price is quoted
        # per the product's OWN unit, not this rule's product_uom, so the result
        # converts against the product's base unit (like the no-rule fallback), NOT
        # by product_uom — otherwise a Dozen-unit rule would divide a per-Unit price
        # by 12.
        if self.rule_type == "Discount":
            discount = self.discount_pct
            price = list_price * (1 - discount / 100)
            price = self._convert_list_price_to_uom(price, product, uom)
            return round_float(price, rounding=currency_rounding)

        # Formula — evaluate the user-authored expression over the pricing namespace.
        # list_price/cost are per the product's own unit, so the result converts the
        # same way (against the product's base unit, not product_uom).
        if self.rule_type == "Formula":
            ns = {
                "list_price": list_price,
                "cost": await pricelist.convert_from(
                    await self._get_cost_price(product_variant), product_currency_id, company_id,
                    as_of_date, required_rate=required_rate,
                ),
                "qty": quantity,
            }
            # `base` exists only when this rule derives from another pricelist. It comes
            # back in THAT pricelist's currency, which need not be this one's — a euro
            # trade list built as "5% off the retail list" reads a sterling base.
            if self.base_pricelist:
                await self.base_pricelist.fetch_related("currency")
                base = await self.base_pricelist.get_product_price(
                    product_variant, quantity=quantity, as_of_date=as_of_date, company_id=company_id,
                    required_rate=required_rate,
                )
                ns["base"] = await pricelist.convert_from(
                    base, self.base_pricelist.currency_id, company_id, as_of_date,
                    required_rate=required_rate,
                )
            try:
                price = float(safe_eval(self.formula, ns))
            except FormulaError as e:
                raise UserError(t("Pricelist rule formula is invalid: {error}", error=e))

            # Apply rounding
            if self.rounding:
                price = self._apply_rounding(price, self.rounding)

            price = self._convert_list_price_to_uom(price, product, uom)
            return round_float(price, rounding=currency_rounding)

        price = self._convert_list_price_to_uom(list_price, product, uom)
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
        # A factor ratio is only meaningful within one UoM category. Mismatched
        # categories are blocked at save for a Product/Variant rule; for the
        # All-Products / Category paths (no single product to validate against) we
        # skip the conversion rather than produce a nonsensical scaled price.
        if not self._uom_same_category(uom):
            return price
        item_factor = self.product_uom.factor or 1.0
        requested_factor = uom.factor or 1.0
        return price * (requested_factor / item_factor)

    def _uom_same_category(self, uom) -> bool:
        """Whether this rule's UoM and the given line UoM share a category.

        Both UoMs' `category` must already be prefetched (get_product_price and
        calculate_price do so); a factor-ratio conversion between them is only valid
        when this returns True.
        """
        if not self.product_uom or not uom:
            return False
        rule_cat = self.product_uom.category
        line_cat = uom.category
        rule_cat_id = rule_cat.id if rule_cat else None
        line_cat_id = line_cat.id if line_cat else None
        return rule_cat_id == line_cat_id

    def _convert_list_price_to_uom(self, price: float, product, uom=None) -> float:
        """Convert a per-product-base-unit price (list/cost derived) to the line UoM.

        Mirrors the no-rule fallback in Pricelist.get_product_price: list_price and
        cost are expressed in the product's OWN unit, so a Discount/Formula result is
        scaled against that base unit — never against the rule's product_uom.

        Example: list-derived $45/Unit, line UoM Dozen (factor 12)
                 → $45 * (12/1) = $540/Dozen. Same unit → unchanged.
        """
        base_uom = product.uom if product else None
        if not base_uom or not uom or base_uom.id == uom.id:
            return price
        base_factor = base_uom.factor or 1.0
        line_factor = uom.factor or 1.0
        return price * (line_factor / base_factor)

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
        # (The unit follows the scope on its own — compute_product_uom.)

    @Model.calculate("applied_on", "product", "product_variant")
    async def compute_product_uom(self):
        """The rule's unit: the targeted product's own.

        The unit qualifies the rule's price and min. quantity against ONE product's unit —
        a scope spanning many products (a category, every product) has no single unit to
        qualify it by, so it has none; and emptying the product takes its unit with it,
        rather than pricing the next pick per the last product's unit.
        """
        await self.fetch_related(
            "product", "product__uom", "product_variant", "product_variant__product",
            "product_variant__product__uom",
        )
        for record in self:
            if record.applied_on == "Product" and record.product:
                product = record.product
            elif record.applied_on == "Variant" and record.product_variant:
                product = record.product_variant.product
            else:
                product = None
            record.product_uom = product.uom if product else None

    @Model.ui_effect("rule_type")
    async def on_rule_type_change(self):
        """Clear irrelevant fields when rule_type changes."""
        if self.rule_type == "Fixed Price":
            self.discount_pct = None
            self.formula = None
            self.base_pricelist = None
        elif self.rule_type == "Discount":
            self.fixed_price = None
            self.formula = None
            self.base_pricelist = None
        elif self.rule_type == "Formula":
            self.fixed_price = None
            self.discount_pct = None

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

    @Model.validate("product_uom", "product", "product_variant", "applied_on")
    async def validate_product_uom_category(self):
        """A rule's UoM must be convertible to the product's own UoM.

        The rule's price and min. quantity are expressed in `product_uom` and are
        converted to the ordering line's UoM by factor ratio at pricing time — a
        conversion only meaningful within one UoM category. Picking a UoM from a
        different category than the product's (e.g. Kilogram for a product sold in
        Units) would silently produce a nonsensical price, so reject it here. Only
        Product/Variant rules bind to a single product whose category we can check;
        All-Products / Category rules drop their UoM (see on_applied_on_change).
        """
        if not self.product_uom:
            return

        if self.applied_on == "Product" and self.product:
            await self.fetch_related("product", "product__uom", "product__uom__category")
            product = self.product
        elif self.applied_on == "Variant" and self.product_variant:
            await self.fetch_related(
                "product_variant",
                "product_variant__product",
                "product_variant__product__uom",
                "product_variant__product__uom__category",
            )
            product = self.product_variant.product
        else:
            return

        product_uom = product.uom if product else None
        if not product_uom:
            return

        await self.fetch_related("product_uom", "product_uom__category")
        rule_cat = self.product_uom.category
        prod_cat = product_uom.category
        rule_cat_id = rule_cat.id if rule_cat else None
        prod_cat_id = prod_cat.id if prod_cat else None
        if rule_cat_id != prod_cat_id:
            raise ValidationError(
                t(
                    "Unit of Measure '{rule_uom}' is not in the same category as the "
                    "product's unit '{prod_uom}', so its price cannot be converted. "
                    "Pick a UoM in the '{prod_uom}' category.",
                    rule_uom=self.product_uom.name,
                    prod_uom=product_uom.name,
                )
            )

    @Model.validate("rule_type", "fixed_price", "discount_pct")
    def validate_rule_type(self):
        """Ensure required price fields are set."""
        if self.rule_type == "Fixed Price" and not self.fixed_price:
            raise ValidationError("Fixed Price is required when Rule Type is 'Fixed Price'.")
        if self.rule_type == "Discount" and self.discount_pct is None:
            raise ValidationError("Discount % is required when Rule Type is 'Discount'.")

    @Model.validate("rule_type", "formula", "base_pricelist")
    def validate_formula(self):
        """Validate a Formula rule's expression before it is ever priced."""
        if self.rule_type != "Formula":
            return
        if not self.formula or not self.formula.strip():
            raise ValidationError("Formula is required when Rule Type is 'Formula'.")
        # `base` is only in scope when the rule derives from another pricelist.
        allowed = set(FORMULA_VARS)
        if self.base_pricelist:
            allowed.add("base")
        try:
            # extract_names also returns helper call names (min/max/…); exclude them.
            used = extract_names(self.formula) - set(_DEFAULT_FUNCTIONS)
            unknown = used - allowed
            if unknown:
                if "base" in unknown and not self.base_pricelist:
                    raise ValidationError(
                        "Formula uses `base`; set 'Derive From Pricelist' to define it."
                    )
                raise ValidationError(
                    t_plural(
                        "Formula uses unknown variable: {unknown}. "
                        "Available: {available}.",
                        "Formula uses unknown variables: {unknown}. "
                        "Available: {available}.",
                        count=len(unknown),
                        unknown=", ".join(sorted(unknown)),
                        available=", ".join(sorted(allowed)),
                    )
                )
            # Dry-run to reject disallowed operators/functions up front.
            safe_eval(self.formula, {n: 1.0 for n in allowed})
        except FormulaError as e:
            raise ValidationError(str(e))

    @Model.validate("date_start", "date_end")
    def validate_dates(self):
        """Ensure date_end is after date_start."""
        if self.date_start and self.date_end and self.date_end < self.date_start:
            raise ValidationError("End Date must be after Start Date.")
