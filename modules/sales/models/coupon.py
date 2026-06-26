from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import round_float
from datetime import date, datetime
import secrets
import string


class FkCouponProduct(Model):
    """Junction table for Coupon to Product many-to-many."""

    _verbose_name = "Coupon Product"

    coupon = ManyToOne(
        "Coupon",
        related_name="product_links",
        required=True,
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="coupon_links",
        required=True,
        on_delete="CASCADE",
    )


class FkCouponCategory(Model):
    """Junction table for Coupon to ProductCategory many-to-many."""

    _verbose_name = "Coupon Category"

    coupon = ManyToOne(
        "Coupon",
        related_name="category_links",
        required=True,
        on_delete="CASCADE",
    )
    category = ManyToOne(
        "ProductCategory",
        related_name="coupon_links",
        required=True,
        on_delete="CASCADE",
    )


class Coupon(Model):
    """
    Unified coupon system for discounts and gift cards.

    Two types:
    - Discount: Admin creates codes that give discounts (%, fixed, free shipping)
    - Gift Card: Purchased as product, has a balance that can be used as payment
    """

    _verbose_name = "Coupon"
    _name_field = "code"
    _track = True
    _order_by = ["created_date DESC"]

    # === Identity ===
    code = Char(
        max_length=50,
        description="Code",
        required=True,
        unique=True,
    )
    name = Char(
        max_length=255,
        description="Name",
        hint="Internal description",
    )
    active = Boolean(
        default=True,
        description="Active",
    )

    # === Type ===
    coupon_type = Selection(
        choices=["Discount", "Gift Card"],
        default="Discount",
        description="Type",
        required=True,
    )

    # === State ===
    state = Selection(
        choices=["Draft", "Active", "Depleted", "Expired", "Cancelled"],
        default="Active",
        description="Status",
    )

    # =========================================================================
    # DISCOUNT FIELDS (when coupon_type = "Discount")
    # =========================================================================

    discount_type = Selection(
        choices=["Percentage", "Fixed Amount", "Free Shipping", "Buy X Get Y"],
        default="Percentage",
        description="Discount Type",
    )

    # Discount values
    discount_percentage = Float(
        description="Discount %",
        default=0.0,
        hint="Percentage discount (e.g., 20 for 20% off)",
    )
    discount_amount = Monetary(
        description="Discount Amount",
        default=0.0,
        hint="Fixed amount discount",
    )
    max_discount_amount = Monetary(
        description="Max Discount",
        hint="Maximum discount when using percentage (optional)",
    )

    # Buy X Get Y
    buy_quantity = Integer(
        description="Buy Quantity",
        hint="For Buy X Get Y: number of items to buy",
    )
    get_quantity = Integer(
        description="Get Quantity",
        hint="For Buy X Get Y: number of items to get free/discounted",
    )
    get_discount_percentage = Float(
        description="Get Discount %",
        default=100.0,
        hint="Discount on 'Get' items (100 = free)",
    )

    # =========================================================================
    # GIFT CARD FIELDS (when coupon_type = "Gift Card")
    # =========================================================================

    initial_balance = Monetary(
        description="Initial Balance",
        default=0.0,
    )
    current_balance = Monetary(
        description="Current Balance",
        calculate="compute_current_balance",
        store=True,
    )

    # Gift card ownership
    purchaser = ManyToOne(
        "Contact",
        related_name="purchased_coupons",
        description="Purchased By",
        on_delete="SET NULL",
    )
    recipient = ManyToOne(
        "Contact",
        related_name="received_coupons",
        description="Recipient",
        on_delete="SET NULL",
        hint="Person who can use this coupon (optional)",
    )
    recipient_email = Char(
        max_length=255,
        description="Recipient Email",
    )
    recipient_message = Text(
        description="Gift Message",
    )

    # Source (for gift cards generated from orders)
    source_order = ManyToOne(
        "SaleOrder",
        related_name="generated_coupons",
        description="Source Order",
        on_delete="SET NULL",
    )
    source_line = ManyToOne(
        "SaleOrderLine",
        related_name="generated_coupons",
        description="Source Line",
        on_delete="SET NULL",
    )

    # =========================================================================
    # COMMON FIELDS
    # =========================================================================

    currency = ManyToOne(
        "Currency",
        related_name="coupons",
        description="Currency",
        on_delete="SET NULL",
    )

    # Restrictions
    min_order_amount = Monetary(
        description="Minimum Order",
        default=0.0,
        hint="Minimum order amount required to use coupon",
    )

    # Product/Category Restrictions
    applies_to = Selection(
        choices=["All Products", "Specific Products", "Specific Categories"],
        default="All Products",
        description="Applies To",
    )
    products = ManyToMany(
        "Product",
        through="FkCouponProduct",
        related_name="coupons",
        description="Products",
    )
    categories = ManyToMany(
        "ProductCategory",
        through="FkCouponCategory",
        related_name="coupons",
        description="Categories",
    )

    # Validity Period
    date_start = Date(
        description="Start Date",
    )
    date_end = Date(
        description="End Date",
        hint="Coupon expires after this date",
    )

    # Usage Limits (for discount coupons)
    usage_limit = Integer(
        description="Total Usage Limit",
        hint="Maximum uses (0 = unlimited)",
    )
    usage_limit_per_customer = Integer(
        description="Per Customer Limit",
        hint="Maximum uses per customer (0 = unlimited)",
    )
    first_order_only = Boolean(
        default=False,
        description="First Order Only",
    )

    # Tracking
    usage_count = Integer(
        description="Times Used",
        calculate="compute_usage_count",
        store=True,
    )

    # Relations
    usages = OneToMany(
        "CouponUsage",
        related_name="coupon",
        description="Usage History",
    )
    transactions = OneToMany(
        "CouponTransaction",
        related_name="coupon",
        description="Transactions",
    )

    # Dates
    created_date = Datetime(
        description="Created",
        default=lambda self: datetime.now(),
    )
    activated_date = Datetime(
        description="Activated",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="coupons",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("usages")
    async def compute_usage_count(self):
        """Count total usages."""
        for record in self:
            await record.fetch_related("usages")
            record.usage_count = len(record.usages or [])

    @Model.calculate("transactions", "transactions__amount", "initial_balance", "coupon_type")
    async def compute_current_balance(self):
        """Compute current balance from transactions (gift cards only)."""
        if self.coupon_type != "Gift Card":
            self.current_balance = 0.0
            return

        await self.fetch_related("transactions")

        balance = self.initial_balance or 0.0
        for tx in self.transactions or []:
            balance += tx.amount or 0.0

        await self.fetch_related("currency")
        rounding = self.currency.rounding if self.currency else 0.01
        self.current_balance = round_float(balance, rounding=rounding)

        # Update state if depleted
        if self.state == "Active" and self.current_balance <= 0:
            self.state = "Depleted"

    # =========================================================================
    # VALIDATION
    # =========================================================================

    async def is_valid(self, order=None, contact=None, amount: float = None) -> tuple[bool, str]:
        """
        Check if coupon is valid for use.

        Returns:
            Tuple of (is_valid, error_message)
        """
        # Check state
        if self.state == "Draft":
            return False, "This coupon has not been activated."
        if self.state == "Depleted":
            return False, "This coupon has no remaining balance."
        if self.state == "Expired":
            return False, "This coupon has expired."
        if self.state == "Cancelled":
            return False, "This coupon has been cancelled."
        if not self.active:
            return False, "This coupon is no longer active."

        # Check date validity
        today = date.today()
        if self.date_start and today < self.date_start:
            return False, "This coupon is not yet valid."
        if self.date_end and today > self.date_end:
            return False, "This coupon has expired."

        # Discount-specific validations
        if self.coupon_type == "Discount":
            # Check usage limit
            if self.usage_limit and self.usage_limit > 0:
                if self.usage_count >= self.usage_limit:
                    return False, "This coupon has reached its usage limit."

            # Check per-customer limit
            if contact and self.usage_limit_per_customer and self.usage_limit_per_customer > 0:
                await self.fetch_related("usages")
                customer_uses = sum(1 for u in (self.usages or []) if u.contact and u.contact.id == contact.id)
                if customer_uses >= self.usage_limit_per_customer:
                    return False, "You have already used this coupon the maximum number of times."

            # Check first order only
            if self.first_order_only and contact:
                env = env_ctx.get()
                SaleOrder = get_model("SaleOrder")
                order_count = await SaleOrder.filter(
                    contact=contact,
                    state__in=["Confirmed", "Done"],
                ).count()
                if order_count > 0:
                    return False, "This coupon is only valid for first orders."

        # Gift card-specific validations
        if self.coupon_type == "Gift Card":
            # Check recipient restriction
            if self.recipient and contact:
                if self.recipient.id != contact.id:
                    return False, "This gift card belongs to another customer."

            # Check balance
            if amount and amount > 0:
                if (self.current_balance or 0) < amount:
                    return False, f"Insufficient balance. Available: {self.current_balance}"

        # Check minimum order amount
        if order and self.min_order_amount and self.min_order_amount > 0:
            order_subtotal = order.subtotal or 0.0
            if order_subtotal < self.min_order_amount:
                return False, f"Minimum order amount of {self.min_order_amount} required."

        return True, ""

    # =========================================================================
    # DISCOUNT CALCULATION
    # =========================================================================

    async def calculate_discount(self, order) -> float:
        """
        Calculate discount amount for an order (discount coupons only).

        Returns:
            Discount amount
        """
        if self.coupon_type != "Discount":
            return 0.0

        await order.fetch_related("lines", "currency")
        await self.fetch_related("products", "categories")

        if self.discount_type == "Free Shipping":
            # Shipping is applied to the order as a dedicated line
            # (is_shipping_line=True, see AddShippingWizard). Free Shipping
            # discounts the full shipping charge so the order total nets it out.
            shipping_total = sum(line.subtotal or 0.0 for line in (order.lines or []) if line.is_shipping_line)
            return shipping_total

        # Get qualifying lines
        qualifying_subtotal = 0.0
        for line in order.lines or []:
            if line.display_type != "Product":
                continue
            if await self._line_qualifies(line):
                qualifying_subtotal += line.subtotal or 0.0

        if qualifying_subtotal <= 0:
            return 0.0

        # Calculate discount
        discount = 0.0

        if self.discount_type == "Percentage":
            discount = qualifying_subtotal * (self.discount_percentage / 100)
            if self.max_discount_amount and self.max_discount_amount > 0:
                discount = min(discount, self.max_discount_amount)

        elif self.discount_type == "Fixed Amount":
            discount = self.discount_amount or 0.0

        elif self.discount_type == "Buy X Get Y":
            discount = await self._calculate_buy_x_get_y(order)

        rounding = order.currency.rounding if order.currency else 0.01
        return round_float(discount, rounding=rounding)

    async def _line_qualifies(self, line) -> bool:
        """Check if an order line qualifies for this coupon."""
        if self.applies_to == "All Products":
            return True

        await line.fetch_related("product_variant", "product_variant__product")
        if not line.product_variant:
            return False

        product = line.product_variant.product
        if not product:
            return False

        if self.applies_to == "Specific Products":
            product_ids = [p.id for p in (self.products or [])]
            return product.id in product_ids

        if self.applies_to == "Specific Categories":
            await product.fetch_related("category")
            if not product.category:
                return False
            category_ids = [c.id for c in (self.categories or [])]
            return product.category.id in category_ids

        return False

    async def _calculate_buy_x_get_y(self, order) -> float:
        """Calculate Buy X Get Y discount."""
        if not self.buy_quantity or not self.get_quantity:
            return 0.0

        qualifying_items = []
        for line in order.lines or []:
            if line.display_type != "Product":
                continue
            if await self._line_qualifies(line):
                unit_price = (line.unit_price or 0.0) * (1 - (line.discount or 0) / 100)
                for _ in range(int(line.quantity or 0)):
                    qualifying_items.append(unit_price)

        if len(qualifying_items) < self.buy_quantity + self.get_quantity:
            return 0.0

        qualifying_items.sort()
        set_size = self.buy_quantity + self.get_quantity
        num_sets = len(qualifying_items) // set_size

        discount = 0.0
        for i in range(num_sets):
            set_start = i * set_size
            for j in range(self.get_quantity):
                item_price = qualifying_items[set_start + j]
                discount += item_price * (self.get_discount_percentage / 100)

        return discount

    # =========================================================================
    # GIFT CARD METHODS
    # =========================================================================

    async def get_usable_amount(self, order_total: float) -> float:
        """Get the amount that can be used from this gift card."""
        if self.coupon_type != "Gift Card":
            return 0.0

        if self.state != "Active":
            return 0.0

        if self.date_end and date.today() > self.date_end:
            return 0.0

        return min(self.current_balance or 0.0, order_total)

    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_activate(cls, records):
        """Activate the coupon."""
        for record in records:
            if record.state not in ["Draft"]:
                raise UserError("Only draft coupons can be activated.")

        await cls.update(records, state="Active", activated_date=datetime.now())

    @Model.method
    async def action_cancel(cls, records):
        """Cancel the coupon."""
        for record in records:
            if record.state not in ["Draft", "Active"]:
                raise UserError("Only draft or active coupons can be cancelled.")

        await cls.update(records, state="Cancelled")

    @Model.method
    async def use_balance(cls, records, amount: float, order=None, description: str = None):
        """
        Use gift card balance.

        Args:
            amount: Amount to deduct
            order: SaleOrder being paid (optional)
            description: Transaction description
        """
        record = records[0]

        if record.coupon_type != "Gift Card":
            raise UserError("Only gift cards have a balance.")

        is_valid, error = await record.is_valid(amount=amount)
        if not is_valid:
            raise UserError(error)

        env = env_ctx.get()
        CouponTransaction = get_model("CouponTransaction")

        await record.fetch_related("company")
        await CouponTransaction.create(
            coupon=record,
            transaction_type="Usage",
            amount=-abs(amount),
            order=order,
            description=description or f"Used on order {order.name if order else ''}",
            company=record.company,
        )

    @Model.method
    async def reload_balance(cls, records, **kwargs):
        """Add balance to gift card."""
        amount = kwargs.get("amount", 0)
        description = kwargs.get("description")
        record = records[0]

        if record.coupon_type != "Gift Card":
            raise UserError("Only gift cards can be reloaded.")

        if record.state not in ["Active", "Depleted"]:
            raise UserError("Can only reload active or depleted gift cards.")

        env = env_ctx.get()
        CouponTransaction = get_model("CouponTransaction")

        await record.fetch_related("company")
        await CouponTransaction.create(
            coupon=record,
            transaction_type="Reload",
            amount=abs(amount),
            description=description or "Balance reload",
            company=record.company,
        )

        if record.state == "Depleted":
            await cls.update([record], state="Active")

    # =========================================================================
    # CODE GENERATION
    # =========================================================================

    async def generate_unique_code(
        cls,
        coupon_type: str = "Discount",
        length: int = 8,
        prefix: str = None,
    ) -> str:
        """Generate a unique coupon code."""
        chars = string.ascii_uppercase + string.digits
        chars = chars.replace("0", "").replace("O", "").replace("I", "").replace("1", "")

        if prefix is None:
            prefix = "GC-" if coupon_type == "Gift Card" else ""

        while True:
            if coupon_type == "Gift Card":
                # Format: GC-XXXX-XXXX-XXXX
                raw = "".join(secrets.choice(chars) for _ in range(12))
                parts = [raw[i : i + 4] for i in range(0, len(raw), 4)]
                code = prefix + "-".join(parts)
            else:
                code = prefix + "".join(secrets.choice(chars) for _ in range(length))

            existing = await cls.filter(code=code).first()
            if not existing:
                return code

    async def create_gift_card_from_order_line(cls, line, recipient_email: str = None, recipient_message: str = None):
        """Create a gift card coupon from an order line."""
        await line.fetch_related("order", "order__contact", "order__company", "order__currency")

        code = await cls.generate_unique_code(coupon_type="Gift Card")
        amount = line.subtotal or (line.unit_price * line.quantity)

        coupon = await cls.create(
            code=code,
            name=f"Gift Card - {line.order.name}",
            coupon_type="Gift Card",
            initial_balance=amount,
            currency=line.order.currency,
            purchaser=line.order.contact,
            recipient_email=recipient_email,
            recipient_message=recipient_message,
            source_order=line.order,
            source_line=line,
            company=line.order.company,
            state="Active",
            activated_date=datetime.now(),
        )

        return coupon


class CouponUsage(Model):
    """Tracks usage of discount coupons."""

    _verbose_name = "Coupon Usage"
    _order_by = ["used_on DESC"]

    coupon = ManyToOne(
        "Coupon",
        related_name="usages",
        required=True,
        on_delete="CASCADE",
        description="Coupon",
    )
    order = ManyToOne(
        "SaleOrder",
        related_name="coupon_usages",
        required=True,
        on_delete="CASCADE",
        description="Order",
    )
    contact = ManyToOne(
        "Contact",
        related_name="coupon_usages",
        on_delete="SET NULL",
        description="Customer",
    )
    used_on = Datetime(
        description="Used On",
        default=lambda self: datetime.now(),
        required=True,
    )
    discount_amount = Monetary(
        description="Discount Amount",
    )
    company = ManyToOne(
        "Company",
        related_name="coupon_usages",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )


class CouponTransaction(Model):
    """Tracks balance transactions for gift card coupons."""

    _verbose_name = "Coupon Transaction"
    _order_by = ["created_date DESC"]

    coupon = ManyToOne(
        "Coupon",
        related_name="transactions",
        required=True,
        on_delete="CASCADE",
        description="Coupon",
    )
    transaction_type = Selection(
        choices=["Initial", "Usage", "Reload", "Refund", "Adjustment", "Expiry"],
        default="Usage",
        description="Type",
        required=True,
    )
    amount = Monetary(
        description="Amount",
        required=True,
        hint="Positive for credits, negative for debits",
    )
    order = ManyToOne(
        "SaleOrder",
        related_name="coupon_transactions",
        description="Order",
        on_delete="SET NULL",
    )
    description = Char(
        max_length=255,
        description="Description",
    )
    created_date = Datetime(
        description="Date",
        default=lambda self: datetime.now(),
        required=True,
    )
    company = ManyToOne(
        "Company",
        related_name="coupon_transactions",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
