# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.currency_convert import convert_currency
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import round_float
from datetime import date, timedelta


class FkPromotionProduct(Model):
    """Junction table for Promotion to Product many-to-many."""

    _verbose_name = "Promotion Product"

    promotion = ManyToOne(
        "Promotion",
        related_name="product_links",
        required=True,
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="promotion_links",
        required=True,
        on_delete="CASCADE",
    )


class FkPromotionCategory(Model):
    """Junction table for Promotion to ProductCategory many-to-many."""

    _verbose_name = "Promotion Category"

    promotion = ManyToOne(
        "Promotion",
        related_name="category_links",
        required=True,
        on_delete="CASCADE",
    )
    category = ManyToOne(
        "ProductCategory",
        related_name="promotion_links",
        required=True,
        on_delete="CASCADE",
    )


class FkPromotionEarnedProduct(Model):
    """Junction table for the products that count towards earning a coupon."""

    _verbose_name = "Promotion Earning Product"

    promotion = ManyToOne("Promotion", related_name="earned_product_links", required=True, on_delete="CASCADE")
    product = ManyToOne("Product", related_name="promotion_earning_links", required=True, on_delete="CASCADE")


class FkPromotionEarnedCategory(Model):
    """Junction table for the categories that count towards earning a coupon."""

    _verbose_name = "Promotion Earning Category"

    promotion = ManyToOne("Promotion", related_name="earned_category_links", required=True, on_delete="CASCADE")
    category = ManyToOne("ProductCategory", related_name="promotion_earning_links", required=True, on_delete="CASCADE")


class FkPromotionRewardProduct(Model):
    """Junction table for the products a Buy X Get Y promotion hands out."""

    _verbose_name = "Promotion Reward Product"

    promotion = ManyToOne(
        "Promotion",
        related_name="reward_product_links",
        required=True,
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="promotion_reward_links",
        required=True,
        on_delete="CASCADE",
    )


class FkPromotionRewardCategory(Model):
    """Junction table for the categories a Buy X Get Y promotion hands out from."""

    _verbose_name = "Promotion Reward Category"

    promotion = ManyToOne(
        "Promotion",
        related_name="reward_category_links",
        required=True,
        on_delete="CASCADE",
    )
    category = ManyToOne(
        "ProductCategory",
        related_name="promotion_reward_links",
        required=True,
        on_delete="CASCADE",
    )


# Quantities are floats, so "did this reach a whole set?" needs a tolerance — otherwise
# three 1/3 kg lines add up to 0.9999999999999999 and the promotion silently misses.
_QTY_EPSILON = 1e-9


def _whole_sets(total: float, per_set: float) -> int:
    """How many complete sets `total` covers."""
    if per_set <= 0:
        return 0
    return int((total + _QTY_EPSILON) // per_set)


class DiscountLine:
    """One line of a document, in the words the discount engine speaks.

    A sales order line and a register line describe the same thing differently —
    `quantity` against `qty`, and only the order has section/note rows — so a rule that
    read either directly could only ever serve one of them. The register used to get a
    cruder second dialect instead: every discount converted into a percentage of the
    whole sale, which cannot express a scoped or buy-X-get-Y promotion and quietly
    rounds a fixed amount into drift. One contract, one engine, both documents.

    `product` is resolved by the document, page-wise, so the engine never walks a
    relation per line.
    """

    __slots__ = ("id", "unit_price", "quantity", "subtotal", "product", "is_shipping")

    def __init__(self, id, unit_price, quantity, subtotal, product, is_shipping=False):
        self.id = id
        self.unit_price = unit_price
        self.quantity = quantity
        self.subtotal = subtotal
        self.product = product
        self.is_shipping = is_shipping


def order_product_subtotal(order) -> float:
    """An order's value before document-level discounts, from its already-loaded lines.

    Read from the lines rather than `order.subtotal`: the order's totals depend on the
    promotion discount, so a promotion reading them back would be a cycle.
    """
    return sum(
        line.subtotal
        for line in (order.lines or [])
        if line.display_type == "Product"
    )


def _same_pool_rewards(segments, buy_qty, get_qty) -> dict:
    """Value given away per line, when the reward comes from the pool that earns it.

    Any qualifying quantity can play either role, so lay the qualifying quantity out
    cheapest-first on a line: the promotion repeats every (buy + get), and within each
    repeat the first `get` — the cheapest part of that set — is what's discounted.
    Quantity past the last complete set earns nothing.
    """
    pool = sorted(
        ((price, qty, line_id) for price, qty, buys, _, line_id in segments if buys),
        key=lambda segment: segment[0],
    )
    period = buy_qty + get_qty
    sets = _whole_sets(sum(qty for _, qty, _ in pool), period)
    if not sets:
        return {}
    participating = sets * period

    def discounted_before(position: float) -> float:
        """Discounted quantity within the first `position` of the pool."""
        position = min(position, participating)
        whole, remainder = divmod(position + _QTY_EPSILON, period)
        return whole * get_qty + min(max(remainder - _QTY_EPSILON, 0.0), get_qty)

    given = {}
    cursor = 0.0
    for price, qty, line_id in pool:
        share = discounted_before(cursor + qty) - discounted_before(cursor)
        if share > 0:
            given[line_id] = given.get(line_id, 0.0) + price * share
        cursor += qty
    return given


def _split_pool_rewards(segments, buy_qty, get_qty) -> dict:
    """Value given away per line, when the reward set is not the set that earns it.

    Rewards are drawn cheapest-first from the reward quantity — and among equal prices,
    from quantity that cannot count towards the buy side, since giving that away costs
    the buy requirement nothing. Quantity spent as a reward leaves the buy pool, so the
    answer is the largest number of sets both sides can still cover.
    """
    rewards = sorted(
        ((price, qty, buys, line_id) for price, qty, buys, is_reward, line_id in segments if is_reward),
        key=lambda segment: (segment[0], segment[2]),
    )
    buy_total = sum(qty for _, qty, buys, _, _ in segments if buys)

    def buy_quantity_spent(taken: float) -> float:
        """Buy-eligible quantity used up by taking the cheapest `taken` as rewards."""
        spent = 0.0
        remaining = taken
        for _, qty, buys, _ in rewards:
            if remaining <= 0:
                break
            portion = min(qty, remaining)
            if buys:
                spent += portion
            remaining -= portion
        return spent

    # Feasibility only ever goes from true to false as the set count grows (the buy pool
    # shrinks while the requirement rises), so the largest workable count is a binary search.
    low = 0
    high = min(
        _whole_sets(sum(qty for _, qty, _, _ in rewards), get_qty),
        _whole_sets(buy_total, buy_qty),
    )
    sets = 0
    while low <= high:
        mid = (low + high) // 2
        available = buy_total - buy_quantity_spent(mid * get_qty)
        if mid and available + _QTY_EPSILON < mid * buy_qty:
            high = mid - 1
        else:
            sets, low = mid, mid + 1
    if not sets:
        return {}

    given = {}
    remaining = sets * get_qty
    for price, qty, _, line_id in rewards:
        if remaining <= 0:
            break
        portion = min(qty, remaining)
        given[line_id] = given.get(line_id, 0.0) + price * portion
        remaining -= portion
    return given


class Promotion(Model):
    """
    A discount rule: what it takes off, which products it covers, and when.

    How it reaches an order is `trigger` — a code the customer enters, or automatically
    on every order that qualifies. Both are the same rule; only the door differs.

    A gift card is NOT one of these. It is stored value that pays for an order rather
    than a rule that reduces one, so it is its own model (see `gift_card.py`) — they
    shared a table once, and 29 of the 41 columns were null on any given row.
    """

    _verbose_name = "Promotion"
    # A coupon IS its code; a promotion is its name and nobody ever types its reference.
    # Keying the display name on `code` showed automatic promotions as "EARN-NEXT-ORDER"
    # in the breadcrumb. Computed rather than switching to `name`, which would have made
    # `name` required on coupons where it is genuinely optional.
    _name_field = "display_label"
    _track = True
    _order_by = ["created_date DESC"]
    # A live promotion is a rule the merchant keeps tuning (dates, figures, products), and an
    # Expired one is revived by setting it Active again with new dates — so only Cancelled,
    # which nothing leads back out of, is final. Its terms are then what the orders in its
    # usage history were discounted under.
    _controlled_edits = [{
        "rows": False,
        "id": "cancelled",
        "condition": "Q(state='Cancelled')",
        "exclusions": ["state", "active"],
        "message": "This promotion is cancelled and can't be changed. Duplicate it to run the offer again.",
    }]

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

    # How a discount reaches an order. A gift card is always a code someone presents, so
    # this is only a choice for a discount — but the answer is true for both, which is why
    # it lives here rather than in a discount-only corner of the model.
    #
    # An automatic promotion is still identified by its `code`: it is the short reference
    # that names it in usage logs and reports. It is simply never entered anywhere —
    # `action_apply_coupon` refuses one, so it cannot also be redeemed by hand on top of
    # applying itself.
    trigger = Selection(
        choices=["Coupon Code", "Automatic", "Earned by Ordering"],
        default="Coupon Code",
        description="How Customers Get This",
        hint="A code they enter, automatically on any qualifying order, or earned by ordering",
    )

    # An "Earned by Ordering" rule IS the reward: its own discount fields are what the
    # issued coupon gives. Pointing at a second promotion made you create two records
    # for one idea, and the picker offered promotions to a promotion — circular.
    #
    # The threshold to EARN is its own number, separate from `min_order_amount`. They
    # gate different orders: this one the order that earns the coupon, that one the
    # later order the coupon is spent on.
    # WHAT has to be bought to earn the coupon. Deliberately its own scope rather than
    # reusing `applies_to`: that one says what the REWARD covers, and "spend 500 on
    # furniture, get 10% off anything" needs the two to differ. Measuring the threshold
    # over the reward's scope would silently make them the same rule.
    earned_when_applies_to = Selection(
        choices=["Any Products", "Specific Products", "Specific Categories"],
        default="Any Products",
        description="Counting",
        hint="Which products count towards the amount that earns the coupon",
    )
    earned_products = ManyToMany(
        "Product",
        through="FkPromotionEarnedProduct",
        related_name="earning_promotions",
        description="Counting Products",
    )
    earned_categories = ManyToMany(
        "ProductCategory",
        through="FkPromotionEarnedCategory",
        related_name="earning_promotions",
        description="Counting Categories",
    )
    earned_when_order_over = Monetary(
        default=0.0,
        description="Earned When Order Is Over",
        hint="Confirming an order above this issues the coupon. Leave empty to issue only by hand.",
        currency_field="currency",
    )
    # Printed with the coupon wherever it reaches the customer. A promotion that a
    # customer can act on generally carries conditions, and they have to travel with it.
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Shown to the customer alongside the offer",
    )
    issued_validity_days = Integer(
        default=30,
        description="Valid For (Days)",
        hint="How long an issued coupon can be used, counted from the day it is issued",
    )
    issued_count = Integer(
        description="Issued",
        aggregate=Count("issued_coupons"),
        store=True,
    )

    display_label = Char(
        max_length=255,
        calculate="compute_display_label",
        store=True,
        description="Name",
    )

    # === State ===
    state = Selection(
        choices=["Draft", "Active", "Expired", "Cancelled"],
        default="Active",
        description="Status",
    )

    # =========================================================================
    # DISCOUNT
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
        hint="How much comes off — 20 for 20% off",
    )
    discount_amount = Monetary(
        description="Discount Amount",
        default=0.0,
        hint="Fixed amount discount",
        currency_field="currency",
    )
    max_discount_amount = Monetary(
        description="Max Discount",
        hint="Ceiling in money on a percentage — 20% off, up to 50. Empty or zero means no ceiling.",
        currency_field="currency",
    )

    # Buy X Get Y.
    # These are QUANTITIES, not counts of items. A promotion can be written against goods
    # sold by weight, length or volume ("buy 2 kg, get 500 g"), so each side is read in the
    # unit the matching order line is sold in — there is no single unit to name here
    # because the promotion's scope can span products that are measured differently.
    buy_quantity = Float(
        description="Buy Quantity",
        hint="How much has to be bought, in each product's own unit of measure",
    )
    get_quantity = Float(
        description="Get Quantity",
        hint="How much is given free or discounted, in each product's own unit of measure",
    )
    get_discount_percentage = Float(
        description="Get Discount %",
        default=100.0,
        hint="Discount on 'Get' items (100 = free)",
    )
    # The "buy" side of the promotion is its own eligibility scope
    # (`applies_to`) — the same lines that qualify for a percentage discount are
    # the ones that count towards the buy requirement. The "get" side is declared
    # separately so a promotion can hand out something other than what was bought
    # ("buy two shirts, get a belt free"); "Same Products" keeps both sides in one
    # pool, where any qualifying unit can play either role.
    reward_scope = Selection(
        choices=["Same Products", "Specific Products", "Specific Categories"],
        default="Same Products",
        description="Get Products From",
        hint="Which items are handed out — the ones bought, or a separate set",
    )
    reward_products = ManyToMany(
        "Product",
        through="FkPromotionRewardProduct",
        related_name="reward_promotions",
        description="Get Products",
    )
    reward_categories = ManyToMany(
        "ProductCategory",
        through="FkPromotionRewardCategory",
        related_name="reward_promotions",
        description="Get Categories",
    )

    # =========================================================================
    # COMMON FIELDS
    # =========================================================================

    currency = ManyToOne(
        "Currency",
        related_name="promotions",
        description="Currency",
        # The fixed amounts below (discount, cap, minimum order) are IN this currency, so it
        # cannot be blank: required, and the promotion's own company's unless stated.
        required=True,
        default=lambda self: get_company_currency(self),
        on_delete="RESTRICT",
    )

    # Restrictions
    min_order_amount = Monetary(
        description="Minimum Order",
        default=0.0,
        hint="Minimum order value before this applies",
        currency_field="currency",
    )

    # Product/Category Restrictions
    applies_to = Selection(
        choices=["All Products", "Specific Products", "Specific Categories"],
        default="All Products",
        description="Applies To",
    )
    products = ManyToMany(
        "Product",
        through="FkPromotionProduct",
        related_name="promotions",
        description="Products",
    )
    categories = ManyToMany(
        "ProductCategory",
        through="FkPromotionCategory",
        related_name="promotions",
        description="Categories",
    )

    # Validity Period
    date_start = Date(
        description="Start Date",
    )
    date_end = Date(
        description="End Date",
        hint="Stops applying after this date",
    )

    # Usage Limits (for discount coupons)
    usage_limit = Integer(
        nullable=True,
        description="Total Usage Limit",
        hint="How many times the code can be redeemed in all. Leave blank (or 0) for no limit.",
    )
    usage_limit_per_customer = Integer(
        nullable=True,
        description="Per Customer Limit",
        hint="How many times one customer can redeem the code. Leave blank (or 0) for no limit.",
    )
    first_order_only = Boolean(
        default=False,
        description="First Order Only",
        hint="Only a customer with no confirmed order yet can redeem the code.",
    )

    # Tracking
    usage_count = Integer(
        description="Times Used",
        aggregate=Count("usages"),
        store=True,
    )
    # What the promotion has actually cost, in one figure on the rule itself — the
    # question "is this worth running" had no answer anywhere in the product, and
    # counting redemptions does not answer it: ten redemptions of a 2% discount and ten
    # of a 40% one read identically. Grouped by the database over the usage log, so a
    # list of promotions costs one query rather than one per row.
    total_discount_given = Monetary(
        description="Discount Given",
        aggregate=Sum("usages__discount_amount"),
        store=True,
        currency_field="currency",
    )
    # Relations
    usages = OneToMany(
        "PromotionUsage",
        related_name="promotion",
        description="Usage History",
    )
    # Dates
    created_date = Datetime(
        description="Created",
        default=lambda self: utc_now(),
    )
    activated_date = Datetime(
        description="Activated",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="promotions",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================



    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate(
        "discount_type", "applies_to", "products", "categories",
        "reward_scope", "reward_products", "reward_categories",
    )
    async def check_scopes_are_populated(self):
        """A "Specific …" scope with nothing chosen matches no order line at all.

        The discount then applies cleanly and takes nothing off — which reads as a broken
        promotion rather than an unfinished one, and only at the till. Refuse it where it
        can still be fixed: at the point someone writes it down.
        """
        if self.applies_to == "Specific Products":
            await self.fetch_related("products")
            if not self.products:
                raise ValidationError(
                    t("Choose at least one product this applies to, or set it to All Products.")
                )
        if self.applies_to == "Specific Categories":
            await self.fetch_related("categories")
            if not self.categories:
                raise ValidationError(
                    t("Choose at least one category this applies to, or set it to All Products.")
                )

        if self.discount_type != "Buy X Get Y":
            return
        if self.reward_scope == "Specific Products":
            await self.fetch_related("reward_products")
            if not self.reward_products:
                raise ValidationError(
                    t("Choose at least one product to give away, or take the reward from the same products.")
                )
        if self.reward_scope == "Specific Categories":
            await self.fetch_related("reward_categories")
            if not self.reward_categories:
                raise ValidationError(
                    t("Choose at least one category to give away, or take the reward from the same products.")
                )

    @Model.validate("discount_type", "buy_quantity", "get_quantity")
    async def check_buy_x_get_y_quantities(self):
        """A Buy X Get Y promotion with a zero on either side discounts nothing.

        Left unchecked it saves cleanly and then silently never fires, which reads
        to the merchant as a broken promotion rather than a misconfigured one.
        """
        if self.discount_type != "Buy X Get Y":
            return
        if not self.buy_quantity or self.buy_quantity <= 0:
            raise ValidationError(t("Buy X Get Y needs a buy quantity greater than zero."))
        if not self.get_quantity or self.get_quantity <= 0:
            raise ValidationError(t("Buy X Get Y needs a get quantity greater than zero."))

    async def update(cls, records, **vals):
        """Re-price the open quotes a change to this promotion affects.

        `automatic_discount` is stored and its dependencies all sit on the ORDER, so
        nothing recomputes when the promotion itself changes. Two consequences, and the
        second is the expensive one:

          * activating a promotion leaves existing quotes at the old price until someone
            edits a line, and
          * a promotion that EXPIRES keeps discounting open quotes — money going out the
            door under an offer that ended.

        Only quotes are re-priced. A Sent quote is a price the customer has already been
        shown, and silently changing it underneath them is worse than it being stale.
        """
        touches_pricing = bool(
            {"state", "active", "date_start", "date_end", "trigger", "discount_type",
             "discount_percentage", "discount_amount", "max_discount_amount",
             "min_order_amount", "applies_to", "buy_quantity", "get_quantity",
             "get_discount_percentage", "reward_scope"} & set(vals)
        )
        result = await super().update(records, **vals)
        if touches_pricing:
            for record in records:
                await record._reprice_open_quotes()
        return result

    async def create(cls, records):
        """A promotion created already Active applies to open quotes at once.

        `update` reprices, but a promotion is usually CREATED live (`state` defaults to
        Active) — and nothing recomputed the quotes then. They kept a stored
        `automatic_discount` of 0 and a total without the discount, while anything that
        evaluated the promotion afresh (the order's form) showed it: one quote reading
        "Promotions 100.00" above a Total that had not taken the 100 off.
        """
        result = await super().create(records)
        for record in result:
            await record._reprice_open_quotes()
        return result

    async def delete(cls, records):
        """A deleted automatic promotion stops discounting the quotes it was reducing."""
        repriced = [(r.trigger, r.company_id) for r in records]
        result = await super().delete(records)
        SaleOrder = get_model("SaleOrder")
        for company_id in {c for trigger, c in repriced if trigger == "Automatic"}:
            quotes = await SaleOrder.filter(state="Quote", company=company_id).all()
            if quotes:
                await SaleOrder.recompute(quotes, "automatic_discount")
        return result

    async def _reprice_open_quotes(self):
        """Recompute the quotes this promotion could be changing the price of."""
        if self.trigger != "Automatic":
            return
        SaleOrder = get_model("SaleOrder")
        quotes = await SaleOrder.filter(state="Quote", company=self.company_id).all()
        if not quotes:
            return
        # One recompute for the whole set — `compute_promotion_discounts` reads its
        # candidate promotions once per recordset, so this is a page, not a loop.
        await SaleOrder.recompute(quotes, "automatic_discount")

    async def cron_reprice_for_date_changes(cls):
        """Re-price open quotes when a promotion's validity window turns over.

        Everything else that changes a promotion goes through `update`, which reprices as
        it writes. A DATE does not: a promotion whose last day was yesterday is simply
        past, with nothing written anywhere — so without this, open quotes keep
        discounting under an offer that has ended.

        Scoped to the companies whose promotions actually changed state around now, so a
        tenant with no seasonal promotions does no work.
        """
        # Every day some company is on: from UTC-12 (yesterday's date) to UTC+14 (tomorrow's),
        # plus the day before each — a repricing it did not need is harmless, a missed one is not.
        utc_day = utc_now().date()
        days = [utc_day + timedelta(days=offset) for offset in (-2, -1, 0, 1)]
        turning = await cls.filter(
            Q(trigger="Automatic"),
            Q(active=True),
            Q(date_start__in=days) | Q(date_end__in=days),
        ).all()
        if not turning:
            return

        SaleOrder = get_model("SaleOrder")
        companies = {p.company_id for p in turning if p.company_id}
        for company_id in companies:
            quotes = await SaleOrder.filter(state="Quote", company=company_id).all()
            if quotes:
                await SaleOrder.recompute(quotes, "automatic_discount")

    async def action_issue_coupon(self):
        """Open the wizard that hands this promotion's coupon to a chosen customer."""
        return {
            "type": "wizard",
            "model": "IssueCouponWizard",
            "title": "Issue Coupon",
            "view": "issue_coupon_wizard_form_view",
            "ctx": {
                "active_id": self.id,
                "default_promotion": self.id,
            },
        }

    async def offer_summary(self, document) -> str:
        """What this promotion gives, in a phrase a customer reads on `document`.

        Not the discount TYPE — "Percentage" tells a customer nothing. The figure and its
        unit are the offer, so they travel together — and a fixed figure is stated in the
        currency of the document the customer is holding.
        """
        if self.discount_type == "Percentage":
            pct = self.discount_percentage
            return t("{percent}% off", percent=round(pct, 2) if pct % 1 else int(pct))
        if self.discount_type == "Fixed Amount":
            await document.fetch_related("currency")
            amount = await self.in_currency_of(self.discount_amount, document)
            if amount is None:
                await self.fetch_related("currency")
                return t("{amount} off", amount=format_monetary(self.discount_amount, self.currency, locale=await ambient_number_locale()))
            return t("{amount} off", amount=format_monetary(amount, document.currency, locale=await ambient_number_locale()))
        if self.discount_type == "Free Shipping":
            return t("Free shipping")
        if self.discount_type == "Buy X Get Y":
            return t("Buy {buy}, get {get}", buy=self.buy_quantity, get=self.get_quantity)
        return ""

    def earning_subtotal(self, lines) -> float:
        """How much of this document counts towards earning the coupon."""
        if self.earned_when_applies_to == "Any Products":
            return sum(line.subtotal for line in lines)
        total = 0.0
        for line in lines:
            if not line.product:
                continue
            if self.earned_when_applies_to == "Specific Products":
                if line.product.id in [p.id for p in (self.earned_products or [])]:
                    total += line.subtotal
            elif self.earned_when_applies_to == "Specific Categories":
                category = line.product.category
                if category and category.id in [c.id for c in (self.earned_categories or [])]:
                    total += line.subtotal
        return total

    async def issue_coupon(self, order=None, contact=None, valid_until=None):
        """Hand this rule's coupon to the order's customer.

        Returns the coupon, or None when the rule has nothing to give or the order has
        already earned one from it — re-confirming an order must not mint a second.
        """
        if self.trigger != "Earned by Ordering":
            return None

        IssuedCoupon = get_model("IssuedCoupon")
        if order:
            # One coupon per (rule, order) — re-confirming must not mint a second.
            already = await IssuedCoupon.filter(issued_from=self.id, source_order=order.id).first()
            if already:
                return already
            await order.fetch_related("contact", "company")
            contact = contact or order.contact

        if valid_until is None and self.issued_validity_days and self.issued_validity_days > 0:
            valid_until = await company_today(order.company_id if order else self.company_id) + timedelta(days=self.issued_validity_days)

        await self.fetch_related("company")
        return await IssuedCoupon.create(
            code=await IssuedCoupon.generate_code(),
            promotion=self,
            issued_from=self,
            contact=contact,
            source_order=order,
            valid_until=valid_until,
            company=order.company if order else self.company,
        )

    @Model.calculate("name", "code", "trigger")
    async def compute_display_label(self):
        """What this record is called on screen.

        A coupon is known by the code people type; anything else by its name, falling
        back to the reference when it has not been named yet.
        """
        for record in self:
            if record.trigger == "Coupon Code":
                record.display_label = record.code or record.name or ""
            else:
                record.display_label = record.name or record.code or ""

    async def in_currency_of(self, amount, document, required=False):
        """`amount` — one of this promotion's own figures — in `document`'s currency.

        The discount, its cap, the minimum order and the earning threshold are all held in
        the promotion's currency; the order or sale they are measured against is in its own.
        Converted at today's rate, as every other test here is judged as of today.

        None when no rate answers (or `required=True` raises): an unconverted figure would
        be a different amount wearing the order's symbol, so the caller treats "no answer"
        as the rule not applying.
        """
        if not amount or not self.currency_id or not document.currency_id:
            return amount
        if self.currency_id == document.currency_id:
            return amount
        return await convert_currency(
            amount, self.currency_id, document.currency_id,
            document.company_id or env_ctx.get().company_id, None, required=required,
        )

    async def in_own_currency(self, amount, document, required=True):
        """`amount`, taken off `document` in its currency, in this promotion's — what the
        usage log stores, so "Discount Given" adds up one currency, not several."""
        if not amount or not self.currency_id or not document.currency_id:
            return amount
        if self.currency_id == document.currency_id:
            return amount
        return await convert_currency(
            amount, document.currency_id, self.currency_id,
            document.company_id or env_ctx.get().company_id, None, required=required,
        )

    async def earned_by(self, document, lines) -> bool:
        """Does `document` (over `lines`) reach this rule's earning threshold?

        No threshold means the rule NEVER issues on its own — it exists to be handed out by
        hand. Reading a blank as "no minimum" would make a half-configured rule mail a
        coupon to every customer who ever orders, which is the wrong way round for a
        mistake to fail.
        """
        if not self.earned_when_order_over or self.earned_when_order_over <= 0:
            return False
        threshold = await self.in_currency_of(self.earned_when_order_over, document)
        return threshold is not None and self.earning_subtotal(lines) >= threshold

    async def qualifies_for(self, order, subtotal: float) -> bool:
        """Is this rule in play for this order?

        Deliberately NOT `is_valid`: that one answers "may this CODE be redeemed",
        which reaches into usage counts and the customer's order history — a query per
        order, in code that runs for a whole page of them at a time. This is the test
        the automatic path can afford (a promotion in the order's own currency costs no
        query at all), and it is the ONE place that decides, so the order total, the
        confirmation log and the per-line indicator cannot disagree about which
        promotions applied.
        """
        if self.company_id and order.company_id and self.company_id != order.company_id:
            return False
        if self.min_order_amount:
            minimum = await self.in_currency_of(self.min_order_amount, order)
            if minimum is None or subtotal < minimum:
                return False
        return True

    def is_live(self, today: date) -> bool:
        """Is this rule switched on and inside its validity window?

        Deliberately query-free: the automatic path asks this for every promotion on every
        order of a page, where a round trip per answer would cost a query per row.
        """
        if self.state != "Active" or not self.active:
            return False
        if self.date_start and today < self.date_start:
            return False
        if self.date_end and today > self.date_end:
            return False
        return True

    async def is_valid(self, order=None, contact=None) -> tuple[bool, str]:
        """
        Check if this promotion may be redeemed by a code right now.

        Returns:
            Tuple of (is_valid, error_message)
        """
        # Check state
        if self.state == "Draft":
            return False, t("This coupon has not been activated.")
        if self.state == "Expired":
            return False, t("This coupon has expired.")
        if self.state == "Cancelled":
            return False, t("This coupon has been cancelled.")
        if not self.active:
            return False, t("This coupon is no longer active.")

        # Check date validity
        today = await company_today(order.company_id if order else self.company_id)
        if self.date_start and today < self.date_start:
            return False, t("This coupon is not yet valid.")
        if self.date_end and today > self.date_end:
            return False, t("This coupon has expired.")

        # Redemption limits govern a CODE: the form offers them (Restrictions → Usage Limits)
        # only for a promotion that is redeemed by one. An automatic promotion never comes
        # through here, so they are hidden for it.
        if self.usage_limit and self.usage_limit > 0:
            if self.usage_count >= self.usage_limit:
                return False, t("This coupon has reached its usage limit.")

        if contact and self.usage_limit_per_customer and self.usage_limit_per_customer > 0:
            await self.fetch_related("usages")
            customer_uses = sum(1 for u in (self.usages or []) if u.contact and u.contact.id == contact.id)
            if customer_uses >= self.usage_limit_per_customer:
                return False, t("You have already used this coupon the maximum number of times.")

        if self.first_order_only and contact:
            SaleOrder = get_model("SaleOrder")
            order_count = await SaleOrder.filter(
                contact=contact,
                state__in=["Confirmed", "Done"],
            ).count()
            if order_count > 0:
                return False, t("This coupon is only valid for first orders.")

        # Check minimum order amount — in the order's currency. Someone is redeeming a code
        # here, so a missing rate is said out loud rather than read as "does not qualify".
        if order and self.min_order_amount and self.min_order_amount > 0:
            minimum = await self.in_currency_of(self.min_order_amount, order, required=True)
            if minimum is None:
                return False, t("This coupon cannot be used in this order's currency.")
            if order.subtotal < minimum:
                await order.fetch_related("currency")
                return False, t(
                    "Minimum order amount of {amount} required.",
                    amount=format_monetary(minimum, order.currency, locale=await ambient_number_locale()),
                )

        return True, ""

    # =========================================================================
    # DISCOUNT CALCULATION
    # =========================================================================

    async def calculate_discount(self, document) -> float:
        """What this rule takes off the document in total."""
        allocation = await self.allocate_discount(document)
        if not allocation:
            return 0.0
        await document.fetch_related("currency")
        rounding = document.currency.rounding if document.currency else 0.01
        return round_float(sum(allocation.values()), rounding=rounding)

    async def allocate_discount(self, document) -> dict:
        """How much this rule takes off EACH line, keyed by line id.

        `document` is anything that can describe its lines through `discount_lines()` —
        a sales order or a register sale. The order-level figure is the sum of these;
        keeping the split is what lets a line show that *it* is the one discounted.
        """
        await self.fetch_related("products", "categories", "reward_products", "reward_categories")
        lines = await document.discount_lines()
        if not lines:
            return {}

        if self.discount_type == "Free Shipping":
            return {
                line.id: line.subtotal
                for line in lines
                if line.is_shipping and line.subtotal > 0
            }

        qualifying = {
            line.id: line.subtotal
            for line in lines
            if line.subtotal > 0 and self._line_qualifies(line)
        }
        qualifying_subtotal = sum(qualifying.values())
        if qualifying_subtotal <= 0:
            return {}

        if self.discount_type == "Buy X Get Y":
            return self._allocate_buy_x_get_y(lines)

        # The cap and the fixed figure are in the promotion's currency, the lines in the
        # document's; one with no rate between them has no amount to give.
        if self.discount_type == "Percentage":
            total = qualifying_subtotal * ((self.discount_percentage) / 100)
            if self.max_discount_amount and self.max_discount_amount > 0:
                cap = await self.in_currency_of(self.max_discount_amount, document)
                if cap is None:
                    return {}
                total = min(total, cap)
        elif self.discount_type == "Fixed Amount":
            amount = await self.in_currency_of(self.discount_amount, document)
            if amount is None:
                return {}
            # Never more than the lines it applies to, or the total goes negative.
            total = min(amount, qualifying_subtotal)
        else:
            return {}

        # A figure stated against the whole document is spread across the lines that
        # earned it, in proportion to what each contributed.
        return {
            line_id: total * (subtotal / qualifying_subtotal)
            for line_id, subtotal in qualifying.items()
        }

    def _line_qualifies(self, line) -> bool:
        """Does this line fall inside the promotion's scope?"""
        if self.applies_to == "All Products":
            return True
        if not line.product:
            return False
        if self.applies_to == "Specific Products":
            return line.product.id in [p.id for p in (self.products or [])]
        if self.applies_to == "Specific Categories":
            category = line.product.category
            if not category:
                return False
            return category.id in [c.id for c in (self.categories or [])]
        return False

    def _line_rewards(self, line) -> bool:
        """Can this line's quantity be handed out as the "get" side?"""
        if self.reward_scope == "Same Products":
            return self._line_qualifies(line)
        if not line.product:
            return False
        if self.reward_scope == "Specific Products":
            return line.product.id in [p.id for p in (self.reward_products or [])]
        if self.reward_scope == "Specific Categories":
            category = line.product.category
            if not category:
                return False
            return category.id in [c.id for c in (self.reward_categories or [])]
        return False

    def _allocate_buy_x_get_y(self, lines) -> dict:
        """Which lines this promotion gives away, and how much off each.

        Both sides are QUANTITIES, not counts of items: a line contributes what it
        actually carries, so 2.5 kg is two and a half and 0.5 kg is a half — not two and
        nothing. Only whole completed sets earn a reward, and what each set gives away is
        charged back to the line it came from.
        """
        buy_qty = self.buy_quantity
        get_qty = self.get_quantity
        if buy_qty <= 0 or get_qty <= 0:
            return {}

        same_pool = self.reward_scope == "Same Products"
        rate = (self.get_discount_percentage) / 100

        segments = []  # (unit_price, quantity, counts_towards_buy, can_be_rewarded, line_id)
        for line in lines:
            if line.quantity <= 0:
                continue
            buys = self._line_qualifies(line)
            rewards = buys if same_pool else self._line_rewards(line)
            if not buys and not rewards:
                continue
            segments.append((line.unit_price, line.quantity, buys, rewards, line.id))

        given = (
            _same_pool_rewards(segments, buy_qty, get_qty)
            if same_pool
            else _split_pool_rewards(segments, buy_qty, get_qty)
        )
        return {line_id: value * rate for line_id, value in given.items() if value > 0}

    # =========================================================================
    # NAVIGATION
    # =========================================================================


    async def action_view_issued_coupons(self):
        """Open the coupons this rule has handed out."""
        await self.fetch_related("issued_coupons")
        coupon_ids = [coupon.id for coupon in (self.issued_coupons or [])]
        if not coupon_ids:
            raise UserError(t("This promotion has not issued any coupons yet."))
        # One record opens AS that record — a count that reads "1" should not hand
        # back a one-row list to click through. Same rule as the Deliveries,
        # Purchases and Invoices buttons.
        if len(coupon_ids) == 1:
            return await get_action(model="IssuedCoupon", record_id=coupon_ids[0])
        return await get_action(
            identifier="issued_coupon_action",
            global_filter=f"Q(id__in={coupon_ids})",
        )

    async def action_view_usages(self):
        """Open this promotion's redemptions — the log behind the Times Used chip."""
        await self.fetch_related("usages")
        usage_ids = [usage.id for usage in (self.usages or [])]
        if not usage_ids:
            raise UserError(t("This promotion has not been used yet."))
        # One record opens AS that record — a count that reads "1" should not hand
        # back a one-row list to click through. Same rule as the Deliveries,
        # Purchases and Invoices buttons.
        if len(usage_ids) == 1:
            return await get_action(model="PromotionUsage", record_id=usage_ids[0])
        return await get_action(
            identifier="promotion_usage_action",
            global_filter=f"Q(id__in={usage_ids})",
        )

    # =========================================================================
    # GIFT CARD METHODS
    # =========================================================================


    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_activate(cls, records):
        """Activate the promotion."""
        for record in records:
            if record.state not in ["Draft"]:
                raise UserError("Only draft coupons can be activated.")

        await cls.update(records, state="Active", activated_date=utc_now())

    @Model.method
    async def action_cancel(cls, records):
        """Cancel the promotion."""
        for record in records:
            if record.state not in ["Draft", "Active"]:
                raise UserError("Only draft or active coupons can be cancelled.")

        await cls.update(records, state="Cancelled")




    # =========================================================================
    # CODE GENERATION
    # =========================================================================




class PromotionUsage(Model):
    """One redemption of a promotion — which order, which customer, how much."""

    _verbose_name = "Promotion Usage"
    _name_field = "promotion"
    _order_by = ["used_on DESC"]

    promotion = ManyToOne(
        "Promotion",
        related_name="usages",
        required=True,
        on_delete="CASCADE",
        description="Promotion",
    )
    # Optional, because a redemption does not only happen on a sales order — the till
    # takes them too, and a usage log that can only describe one of the two channels
    # reports half the business as if it were all of it. The POS bridge adds its own
    # `pos_sale` alongside this; exactly one of them is set.
    order = ManyToOne(
        "SaleOrder",
        related_name="promotion_usages",
        on_delete="CASCADE",
        description="Order",
    )
    contact = ManyToOne(
        "Contact",
        related_name="promotion_usages",
        on_delete="SET NULL",
        description="Customer",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    used_on = Datetime(
        description="Used On",
        default=lambda self: utc_now(),
        required=True,
    )
    discount_amount = Monetary(
        description="Discount Amount",
        currency_field="currency",
    )
    # Currency the discount is expressed in — the promotion's. Every writer converts what the
    # order or sale gave up into it (`Promotion.in_own_currency`), so the promotion's
    # "Discount Given" is one sum in one currency.
    currency = ManyToOne(
        "Currency",
        related_name="promotion_usages_currency",
        description="Currency",
        related_field="promotion__currency",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="promotion_usages",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )


