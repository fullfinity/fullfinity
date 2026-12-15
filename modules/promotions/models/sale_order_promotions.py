# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import is_zero, round_float
import math

from fullfinity.engine.currency_convert import amount_in

from ._allocation import allocate_rounded
from .promotion import order_product_subtotal
from fullfinity.engine.template_compiler import currency_display_dict


def gift_card_tender_label(card):
    """What a gift card tendered on a document is called there: a loyalty redemption by the
    points it spent ("Loyalty Points (320 pts)"), any other card by its code. One answer for
    the order form, the portal and the printed quote."""
    if card is None:
        return t("Gift Card")
    if card.source == "Loyalty Redemption":
        if card.redeemed_points:
            return t("Loyalty Points ({points} pts)", points=f"{card.redeemed_points:g}")
        return t("Loyalty Points")
    return t("Gift Card {code}", code=card.code)


class SaleOrderPromotions(Model):
    """Adds promotions, gift cards and loyalty onto SaleOrder.

    Lives in the optional `promotions` module: the base order carries no
    promotion/gift-card awareness, and these fields + the total/confirm seams feed
    in through `get_additional_discounts()` and `_on_order_confirmed()`.
    """

    __inherit__ = "SaleOrder"

    # === Promotions & gift cards ===
    # Codes are applied through the Apply Coupon wizard (action_apply_coupon_wizard),
    # which runs against the saved order so a gift-card payment record can be created.

    # A promotion redeemed by CODE on this order (an automatic one is not chosen, so it
    # has nothing to store here — see `automatic_discount`).
    promotion = ManyToOne(
        "Promotion",
        related_name="discount_orders",
        description="Coupon Applied",
        on_delete="SET NULL",
        hint="Promotion redeemed by code on this order",
    )
    # Set when the code entered was an ISSUED coupon rather than a campaign code. The
    # coupon is not spent here — an order that never confirms must not burn it.
    issued_coupon = ManyToOne(
        "IssuedCoupon",
        related_name="applied_orders",
        description="Issued Coupon",
        on_delete="SET NULL",
    )
    coupon_discount = Monetary(
        description="Coupon Discount",
        calculate="compute_promotion_discounts",
        store=True,
        currency_field="currency",
    )

    # === Automatic promotions ===
    # A promotion is not attached to the order the way a coupon is: nobody chose it, so
    # there is nothing to store a choice in. What the order carries is the amount the
    # qualifying promotions came to, recomputed whenever its lines change — and the list
    # of which ones applied, written at confirmation so the total stays explainable.
    automatic_discount = Monetary(
        description="Promotions",
        calculate="compute_promotion_discounts",
        store=True,
        currency_field="currency",
        hint="Discount from promotions that apply to this order on their own",
    )

    # Which lines those two discounts come off, {line id: amount}, summing exactly to
    # coupon_discount + automatic_discount. A coupon reduces the price of specific goods,
    # so the tax on them falls with it (SaleOrder.document_discount_allocation); and an
    # invoice raised later must split the discount by the same lines even after an
    # automatic promotion has ended — so it is stored, not re-derived.
    discount_allocation = JSON(
        description="Discount Allocation",
        calculate="compute_promotion_discounts",
        store=True,
    )

    # The base "Discount" row is `total_discount`, which is a ROLL-UP — it already
    # contains the coupon and promotion amounts this module itemises beside it. Showing
    # both reads as double-counting: a $136.30 promotion appeared as "Promotions 136.30"
    # and "Discount 136.30", two rows for one deduction. This is the part of the roll-up
    # that is NOT itemised — the discount given on the lines themselves — so the totals
    # block adds up to the total a reader can see.
    line_discount = Monetary(
        description="Discount",
        calculate="compute_line_discount",
        store=True,
        currency_field="currency",
        hint="Discount given on the order lines, before coupons and promotions.",
    )

    # Gift cards tendered against this order (a payment, not a discount)
    applied_gift_cards = OneToMany(
        "SaleOrderGiftCard",
        related_name="order",
        description="Gift Cards Applied",
    )
    gift_card_amount = Monetary(
        description="Gift Card Amount",
        calculate="compute_gift_card_amount",
        store=True,
        currency_field="currency",
    )
    # One row per tender the totals block draws, named by what it is — a card by its code, a
    # loyalty redemption by the points it spent — as the tax breakdown names each tax.
    tender_breakdown = JSON(
        description="Paid With",
        calculate="compute_tender_breakdown",
        store=False,
    )
    amount_due = Monetary(
        description="Amount Due",
        calculate="compute_amount_due",
        store=True,
        currency_field="currency",
        hint="Total minus gift cards applied",
    )

    # Gift cards SOLD on this order — minted at confirmation
    generated_gift_cards = OneToMany(
        "GiftCard",
        related_name="source_order",
        description="Generated Gift Cards",
    )

    # =========================================================================
    # TOTAL SEAM — re-declare compute_totals' dependency on coupon_discount so
    # totals recompute when a coupon is applied, and feed the discount in via the
    # base get_additional_discounts() hook.
    # =========================================================================

    # Every dependency the base declares, plus the promotions' own: this declaration REPLACES
    # the base's, so one left out here stops refreshing the order — `lines__cost` was, and an
    # order's total cost and margin ignored a line's cost changing wherever Promotions was on.
    @Model.calculate(
        "lines",
        "lines__subtotal",
        "lines__price_total",
        "lines__taxes",
        "lines__cost",
        "lines__quantity",
        "global_discount",
        "global_discount_type",
        "coupon_discount",
        "automatic_discount",
        "discount_allocation",
    )
    async def compute_totals(self):
        for record in self:
            await record._recompute_order_totals()

    @Model.calculate(
        "lines",
        "lines__taxes",
        "lines__subtotal",
        "lines__price_total",
        "global_discount",
        "global_discount_type",
        "discount_allocation",
    )
    async def compute_tax_breakdown(self):
        """Re-declared so the breakdown follows the coupon: the base breakdown reads
        `document_discount_allocation`, which this module fills."""
        await super().compute_tax_breakdown()

    async def report_portal_qr(self):
        """Add the coupons this order earned to the printed document.

        Extends the base report data rather than replacing the action: a report action
        names one `data_method`, and a bridge cannot patch another module's action. The
        method is on this model, so overriding it is the seam that exists.

        Without this the feature is invisible — confirmation mints a code, the customer
        is never told, and it expires unused.
        """
        data = await super().report_portal_qr() or {}

        IssuedCoupon = get_model("IssuedCoupon")
        issued = await IssuedCoupon.filter(source_order=self.id).all()
        earned = []
        for coupon in issued:
            await coupon.fetch_related("promotion")
            promotion = coupon.promotion
            earned.append({
                "code": coupon.code,
                "offer": await promotion.offer_summary(self) if promotion else "",
                "valid_until": coupon.valid_until,
                "terms": promotion.terms_conditions if promotion else None,
            })
        data["earned_coupons"] = earned
        return data

    async def discount_lines(self):
        """This order's lines, in the words the discount engine speaks.

        Section and note rows are not things anyone can discount, so they never reach it.
        The product is resolved here, once for the page, so the engine never walks a
        relation per line.
        """
        from ._discount_line import DiscountLine

        await self.fetch_related(
            "lines",
            "lines__product_variant",
            "lines__product_variant__product",
            "lines__product_variant__product__category",
        )
        out = []
        for line in self.lines or []:
            if line.display_type != "Product":
                continue
            variant = line.product_variant
            out.append(DiscountLine(
                id=line.id,
                unit_price=line.unit_price * (1 - line.discount / 100),
                quantity=float(line.quantity),
                subtotal=line.subtotal,
                product=variant.product if variant else None,
                is_shipping=bool(line.is_shipping_line),
            ))
        return out

    async def get_additional_discounts(self) -> float:
        return (self.coupon_discount) + (self.automatic_discount)

    async def document_discount_allocation(self) -> dict:
        return dict(self.discount_allocation or {})

    @Model.calculate(
        "promotion", "lines", "lines__subtotal", "lines__quantity", "lines__unit_price", "company",
        "promotion_usages",
    )
    async def compute_promotion_discounts(self):
        """The coupon and automatic-promotion discounts, and the lines they come off.

        Both are worked out per line by the discount engine (`allocate_discount`); the
        totals are the sums. A line never gives up more than its net — the coupon first,
        then the promotions stacked on what is left — so no line's taxable base goes
        negative and no order total below zero. The stored allocation is rounded so it
        sums to the two totals exactly (`allocate_rounded`).

        Which automatic promotions are in play is `_automatic_candidates`: the live ones
        while quoting, the ones the order was confirmed with afterwards.

        The candidate promotions are read ONCE for the whole recordset, and the line data
        they judge is prefetched the same way — a compute runs on a page of orders, so a
        query per order would cost a round trip per row on every list showing a total.
        """
        if not len(self):
            return
        candidates = await self._automatic_candidates()

        # Everything `_line_qualifies` walks, loaded a level at a time for the whole page.
        await self.fetch_related(
            "promotion",
            "lines",
            "currency",
            "lines__product_variant",
            "lines__product_variant__product",
            "lines__product_variant__product__category",
        )

        for record in self:
            rounding = record.currency.rounding if record.currency else 0.01
            nets = {
                line.id: line.subtotal
                for line in (record.lines or [])
                if line.display_type == "Product"
            }
            coupon = {}
            if record.promotion:
                for line_id, amount in (await record.promotion.allocate_discount(record)).items():
                    coupon[line_id] = min(amount, nets.get(line_id, 0.0))
            automatic = {}
            in_play = candidates.get(record.id if record.id else id(record), [])
            if in_play:
                subtotal = order_product_subtotal(record)
                for promotion in in_play:
                    if not await promotion.qualifies_for(record, subtotal):
                        continue
                    for line_id, amount in (await promotion.allocate_discount(record)).items():
                        automatic[line_id] = automatic.get(line_id, 0.0) + amount
                # Promotions stack, so each line's pile is capped at what is left of it.
                automatic = {
                    line_id: min(amount, max(0.0, nets.get(line_id, 0.0) - coupon.get(line_id, 0.0)))
                    for line_id, amount in automatic.items()
                }
            record.coupon_discount = round_float(sum(coupon.values()), rounding=rounding)
            record.automatic_discount = round_float(sum(automatic.values()), rounding=rounding)
            combined = dict(coupon)
            for line_id, amount in automatic.items():
                combined[line_id] = combined.get(line_id, 0.0) + amount
            record.discount_allocation = allocate_rounded(
                combined,
                record.coupon_discount + record.automatic_discount,
                rounding,
            )

    _QUOTING_STATES = ("Quote", "Sent")

    async def _automatic_candidates(self, fresh=False):
        """`{order key: [Promotion]}` — the automatic promotions each order of the page is
        judged against (keyed by id, or by `id(record)` for an unsaved one).

        While the order is a quote that is whatever is live on its company's day. Once it is
        confirmed the offer is part of the agreed price, so it is the promotions it was
        CONFIRMED with — the usage log written at confirmation — whether or not they have
        ended since, and a promotion that started afterwards does not join. The amounts
        still follow the lines: a confirmed order's lines stay open (quantity, price, a line
        added), and each recorded promotion is worked out again on them. `fresh=True` asks
        the quoting question of a confirmed order: confirmation itself, which is what
        decides the set.

        One answer for the order total and the usage log, so the two cannot disagree.
        """
        Promotion = get_model("Promotion")
        prefetch = ("products", "categories", "reward_products", "reward_categories")
        quoting, settled = [], []
        for record in self:
            if fresh or not record.id or record.state in self._QUOTING_STATES:
                quoting.append(record)
            else:
                settled.append(record)

        out = {}
        if quoting:
            live_rules = await (
                Promotion.filter(trigger="Automatic", state="Active", active=True)
                .prefetch_related(*prefetch)
                .all()
            )
            for record in quoting:
                # Live on THIS order's company's day: a page can hold orders of several companies.
                today = await company_today(record.company_id)
                out[record.id if record.id else id(record)] = [
                    promotion for promotion in live_rules if promotion.is_live(today)
                ]
        if settled:
            rows = await get_model("PromotionUsage").filter(
                order__in=[record.id for record in settled], promotion__trigger="Automatic"
            ).all()
            recorded = {}
            for row in rows:
                recorded.setdefault(row.order_id, set()).add(row.promotion_id)
            ids = set().union(*recorded.values()) if recorded else set()
            # Archived since, possibly: the order was still confirmed under it.
            rules = (
                await Promotion.filter(id__in=sorted(ids)).include_archived()
                .prefetch_related(*prefetch).all()
            ) if ids else []
            by_id = {promotion.id: promotion for promotion in rules}
            for record in settled:
                out[record.id] = [
                    by_id[pid] for pid in sorted(recorded.get(record.id, ())) if pid in by_id
                ]
        return out

    async def _applied_promotions(self, fresh=False):
        """The automatic promotions that qualify for THIS order, with what each took off."""
        candidates = (await self._automatic_candidates(fresh=fresh)).get(self.id, [])
        await self.fetch_related("lines")
        subtotal = order_product_subtotal(self)
        applied = []
        for promotion in candidates:
            if not await promotion.qualifies_for(self, subtotal):
                continue
            amount = await promotion.calculate_discount(self)
            if amount > 0:
                applied.append((promotion, amount))
        return applied

    @Model.calculate("total_discount", "coupon_discount", "automatic_discount")
    async def compute_line_discount(self):
        """The discount that is not already itemised on its own row."""
        await self.fetch_related("currency")
        for record in self:
            rounding = record.currency.rounding if record.currency else 0.01
            itemised = record.coupon_discount + record.automatic_discount
            record.line_discount = round_float(
                max(0.0, record.total_discount - itemised), rounding=rounding
            )

    @Model.calculate("applied_gift_cards", "applied_gift_cards__amount")
    async def compute_gift_card_amount(self):
        """Total tendered from gift cards on this order."""
        for record in self:

            total = 0.0
            for gc in record.applied_gift_cards or []:
                total += gc.amount

            await record.fetch_related("currency")
            rounding = record.currency.rounding if record.currency else 0.01
            record.gift_card_amount = round_float(total, rounding=rounding)

    @Model.calculate(
        "applied_gift_cards", "applied_gift_cards__amount",
        "applied_gift_cards__gift_card", "currency",
    )
    async def compute_tender_breakdown(self):
        """`[{name, amount, currency}]` — what each applied card took off the amount due."""
        await self.fetch_related("currency", "applied_gift_cards", "applied_gift_cards__gift_card")
        for record in self:
            rows = []
            for application in sorted(record.applied_gift_cards or [], key=lambda a: a.id or 0):
                rows.append({
                    "name": gift_card_tender_label(application.gift_card),
                    "amount": -(application.amount),
                    "currency": currency_display_dict(record.currency),
                })
            record.tender_breakdown = rows

    @Model.calculate("total", "gift_card_amount")
    async def compute_amount_due(self):
        """Compute amount due after gift cards."""
        for record in self:
            total = record.total
            gc_amount = record.gift_card_amount

            await record.fetch_related("currency")
            rounding = record.currency.rounding if record.currency else 0.01
            record.amount_due = round_float(max(0, total - gc_amount), rounding=rounding)

    # =========================================================================
    # CONFIRM SEAM
    # =========================================================================

    async def _on_order_confirmed(self):
        """Record promotion usage, settle gift-card payments, and generate any gift
        cards sold on the order — run after confirmation via the base seam.

        super() first: every module extending the seam answers through it (the shop's
        confirmation email, event tickets, course enrolments, subscriptions). Without it,
        installing Promotions silently stopped all of them whenever it was composed last."""
        await super()._on_order_confirmed()
        await self._settle_promotion_usage(fresh=True)
        await self._issue_earned_coupons()
        await self._spend_issued_coupon()
        await self._process_gift_card_payments()
        await self._generate_gift_cards()
        await self._settle_loyalty_points()

    # =========================================================================
    # A CONFIRMED ORDER THAT CHANGES
    # =========================================================================

    # What confirmation recorded follows from these: the promotion usage log (the
    # discounts), the loyalty points earned (the untaxed total) and the gift-card tenders
    # (the total). A confirmed order's lines stay open, so any of them can still move.
    _SETTLED_FROM = frozenset({"coupon_discount", "automatic_discount", "total", "total_tax"})

    async def update(cls, records, **vals):
        """Keep what confirmation recorded in step with a confirmed order that changes.

        Coupons, gift cards and loyalty redemptions are part of the agreed price or payment
        and are only taken while quoting — but the order's lines are not frozen at
        confirmation (a quantity grows, a line is added), and the discount, the points
        earned and what the cards paid are all measured on those lines. Recorded once at
        confirmation and never again, they described an order that no longer existed.
        """
        result = await super().update(records, **vals)
        if "state" not in vals and cls._SETTLED_FROM.intersection(vals):
            for record in records:
                if record.state == "Confirmed":
                    await record._resettle_confirmed_order()
        return result

    async def _resettle_confirmed_order(self):
        await self._settle_promotion_usage()
        await self._settle_gift_card_tenders()
        await self._settle_loyalty_points()

    # =========================================================================
    # LOYALTY
    # =========================================================================

    # Points are held to 0.01 (LoyaltyCard/LoyaltyTransaction round every movement there), so
    # a redemption is quantised to the same step BEFORE it is valued: the debit and the credit
    # are then computed from one number.
    _LOYALTY_POINTS_STEP = 0.01

    async def _loyalty_points_on_order(self) -> float:
        """Net points this order has moved onto the customer's card (earned, less any
        taken back). Redemptions are spending, not earning, and are not counted."""
        rows = await get_model("LoyaltyTransaction").filter(
            sale_order=self.id, type__in=["Earn", "Adjustment"]
        ).all()
        return round_float(sum(row.points for row in rows), rounding=0.01)

    async def _loyalty_points_due(self):
        """`(program, points)` this order earns as it stands: the programme's rate on the
        untaxed amount actually charged — after line, global, coupon and promotion
        discounts — in the COMPANY's currency (the programme's points are per unit of it).
        The same rule the till applies."""
        if not self.contact_id:
            return None, 0.0
        program = await get_model("LoyaltyProgram").resolve_for_company(self.company_id)
        if not program:
            return None, 0.0
        await self.fetch_related("currency", "company", "company__currency")
        net = self.total - self.total_tax
        if self.company and self.company.currency:
            net = await amount_in(
                net, self.currency, self.company.currency, company_id=self.company_id,
                as_of_date=self.date,
            )
        return program, max(0.0, round_float(program.earned_for(net), rounding=0.01))

    async def _settle_loyalty_points(self):
        """Bring the points this order holds on the customer's card to what it earns now.

        At confirmation that is the first credit; on a confirmed order that changed, the
        difference is posted as an adjustment — up when it grew, down when it shrank — so
        the card always reflects the order as it is. Idempotent: an order already holding
        what it earns moves nothing (confirmed, then reconfirmed after a reset, included).
        """
        program, due = await self._loyalty_points_due()
        held = await self._loyalty_points_on_order()
        # Points, not money: held to the programme's step.
        delta = round_float(due - held, rounding=self._LOYALTY_POINTS_STEP)
        if is_zero(delta, rounding=self._LOYALTY_POINTS_STEP):
            return
        LoyaltyTransaction = get_model("LoyaltyTransaction")
        first = await LoyaltyTransaction.filter(sale_order=self.id, type="Earn").first()
        if first is None:
            if delta <= 0 or program is None:
                return
            card = await get_model("LoyaltyCard").for_contact(self.contact_id, program)
            await card.earn(
                delta, reference=t("Sales order {name}", name=self.name), order=self,
                contact=self.contact_id,
            )
            return
        await LoyaltyTransaction.create(
            card=first.card_id,
            contact=self.contact_id,
            type="Adjustment",
            points=delta,
            description=t("Sales order {name} changed", name=self.name),
            sale_order=self,
        )

    async def _reverse_loyalty_points(self):
        """Take back what this order earned when it is cancelled."""
        earned = await self._loyalty_points_on_order()
        if earned <= 0:
            return
        transaction = await get_model("LoyaltyTransaction").filter(
            sale_order=self.id, type="Earn"
        ).first()
        await get_model("LoyaltyTransaction").create(
            card=transaction.card_id,
            type="Adjustment",
            points=-earned,
            description=t("Sales order {name} cancelled", name=self.name),
            sale_order=self,
        )

    async def _check_cancellable(self):
        """An order whose gift card has already paid an invoice cannot be cancelled: the card's
        value is spent on a posted document, and the way back is a credit note, exactly as for
        any other invoiced order. (Sales refuses an invoiced order already; this names the gift
        card for the case where only its payment ties the order to a posted invoice.)"""
        await super()._check_cancellable()
        await self.fetch_related("applied_gift_cards")
        for application in self.applied_gift_cards or []:
            if await application.settled_an_invoice():
                raise UserError(t(
                    "A gift card on this order has already paid its invoice, so the order can't "
                    "be cancelled. Issue a credit note instead."
                ))

    async def action_cancel(self):
        result = await super().action_cancel()
        await self._reverse_loyalty_points()
        # A cancelled order redeemed nothing: its usage would count against the promotion's
        # limits and inflate what it gave away. Confirming it again records it afresh.
        with elevate():
            await get_model("PromotionUsage").filter(order=self.id).delete()
        await self.fetch_related("applied_gift_cards")
        for application in self.applied_gift_cards or []:
            await application.reverse_payment()
        return result

    async def loyalty_balance(self):
        """`(program, card)` for this order's customer on its company's programme —
        either may be None (no programme run, or no card yet). The card is the commercial
        entity's: a person ordering for their company spends the company's points."""
        program = await get_model("LoyaltyProgram").resolve_for_company(self.company_id)
        if not program or not self.contact_id:
            return program, None
        card = await get_model("LoyaltyCard").find_for_contact(self.contact_id, program)
        return program, card

    async def redeem_loyalty_points(self, raw_points):
        """Spend `raw_points` of the customer's points on this order.

        The points become store credit — a gift card minted for exactly their value,
        applied to the order as a payment — so a redemption reduces the amount due the way
        it does at the till, and is settled, refunded and reported by the gift-card
        machinery rather than a second one. The online cart and the back office's Redeem
        Loyalty Points both come through here. Returns the card minted.
        """
        if self.state not in ("Quote", "Sent"):
            raise UserError(t("Loyalty points can only be redeemed on a quote."))
        try:
            points = float(raw_points)
        except (TypeError, ValueError):
            points = 0.0
        if not math.isfinite(points):
            points = 0.0
        points = round_float(points, rounding=self._LOYALTY_POINTS_STEP)
        if points <= 0:
            raise UserError(t("Enter how many points to redeem."))
        if not self.contact_id:
            raise UserError(t("Choose the customer before redeeming loyalty points."))

        program, card = await self.loyalty_balance()
        if not program or not card:
            raise UserError(t("No loyalty card found."))
        if program.min_redeem_points and points < program.min_redeem_points:
            raise UserError(t("Redeem at least {points} points.", points=f"{program.min_redeem_points:g}"))

        await self.fetch_related("currency", "company", "company__currency")
        value = program.value_of(points)
        if self.company and self.company.currency:
            # The programme values a point in the company's currency; the credit is spent
            # on a document in its own.
            value = await amount_in(
                value, self.company.currency, self.currency, company_id=self.company_id
            )
            await self.fetch_related("currency")
            rounding = self.currency.rounding if self.currency else 0.01
            value = round_float(value, rounding=rounding)
        if value <= 0:
            raise UserError(t("That is too few points to be worth anything. Redeem more."))
        # Debit exactly the quantised amount that was valued (raises if the balance is short).
        await card.redeem(
            points, reference=t("Redeemed on {name}", name=self.name), order=self, contact=self.contact_id
        )
        GiftCard = get_model("GiftCard")
        credit = await GiftCard.create(
            code=await GiftCard.generate_unique_code(prefix="LOY-"),
            name=t("Loyalty redemption ({points} pts)", points=f"{points:g}"),
            source="Loyalty Redemption",
            redeemed_points=points,
            initial_balance=value,
            state="Active",
            active=True,
            currency=self.currency_id,
            company=self.company_id,
            recipient=self.contact_id,
        )
        await self.action_apply_coupon(credit.code)
        return credit

    async def action_redeem_loyalty_wizard(self):
        """Open the wizard that spends the customer's loyalty points on this quote."""
        if self.state not in ("Quote", "Sent"):
            raise UserError(t("Loyalty points can only be redeemed on a quote."))
        return {
            "type": "wizard",
            "model": "RedeemLoyaltyWizard",
            "title": t("Redeem Loyalty Points"),
            "view": "redeem_loyalty_wizard_form_view",
            "ctx": {"active_id": self.id, "default_order": self.id},
        }

    async def _settle_promotion_usage(self, fresh=False):
        """Make this order's promotion usage log say what it took off, one row per promotion.

        The code-redeemed promotion and each automatic one that reduced the order. An
        automatic promotion leaves no trace on the order the way a code does — the total
        simply comes out lower — so without the log there is no answer to "which promotion
        was that, and how often has it run?" once the order is confirmed; and the log is
        also what fixes which automatic promotions a confirmed order keeps
        (`_automatic_candidates`).

        Written at confirmation (`fresh=True`, which decides the set) and again whenever a
        confirmed order's discount changes, so the amounts follow the order. Rows are
        updated in place, never duplicated: a reconfirmed order has one row per promotion.
        """
        await self.fetch_related("promotion", "contact", "company")
        due = {}
        if self.promotion:
            due[self.promotion.id] = (
                self.promotion, await self.promotion.in_own_currency(self.coupon_discount, self)
            )
        for promotion, amount in await self._applied_promotions(fresh=fresh):
            due[promotion.id] = (promotion, await promotion.in_own_currency(amount, self))

        # The log is bookkeeping that follows the order, not something a seller edits: a
        # sales user may change a confirmed order's lines but holds no write on the log,
        # so it is kept on the system's authority — as the gift-card payment is.
        with elevate():
            await self._write_promotion_usage(due)

    async def _write_promotion_usage(self, due):
        PromotionUsage = get_model("PromotionUsage")
        existing = await PromotionUsage.filter(order=self.id).all()
        kept, stale = {}, []
        for row in existing:
            if row.promotion_id in due and row.promotion_id not in kept:
                kept[row.promotion_id] = row
            else:
                stale.append(row)
        if stale:
            await PromotionUsage.delete(stale)
        for promotion_id, row in kept.items():
            amount = due[promotion_id][1]
            if row.discount_amount != amount:
                await row.update(discount_amount=amount)
        missing = [entry for pid, entry in due.items() if pid not in kept]
        if missing:
            await PromotionUsage.create([
                {
                    "promotion": promotion,
                    "order": self,
                    "contact": self.contact,
                    "discount_amount": amount,
                    "company": self.company,
                }
                for promotion, amount in missing
            ])

    async def _settle_gift_card_tenders(self):
        """Give back what the gift cards paid beyond a confirmed order's total.

        A card pays at most what is due. When the order later shrinks below what its cards
        paid, the excess goes back onto the cards — the most recently applied first —
        rather than sitting as an unexplained credit on the customer's account while the
        card itself reads spent. A card whose payment has already settled an invoice stays
        as it is: that money is on a posted document, and the way back there is a credit
        note.
        """
        await self.fetch_related("applied_gift_cards", "currency")
        rounding = self.currency.rounding if self.currency else 0.01
        excess = round_float(self.gift_card_amount - self.total, rounding=rounding)
        if excess <= 0:
            return
        applications = sorted(
            self.applied_gift_cards or [], key=lambda a: a.id or 0, reverse=True
        )
        for application in applications:
            if excess <= 0:
                break
            if await application.settled_an_invoice():
                continue
            cut = min(excess, application.amount)
            await application.reduce_by(
                cut, description=t("Order {name} changed", name=self.name)
            )
            excess = round_float(excess - cut, rounding=rounding)

    async def _spend_issued_coupon(self):
        """Mark the redeemed coupon used, now that the order is real."""
        await self.fetch_related("issued_coupon")
        if not self.issued_coupon:
            return
        IssuedCoupon = get_model("IssuedCoupon")
        await IssuedCoupon.mark_used([self.issued_coupon], order=self)

    async def _issue_earned_coupons(self):
        """Hand out the coupons this order earned.

        Runs at confirmation, not on the quote: a coupon issued against an order that
        never happens is a promise to a customer who never bought anything.
        """
        Promotion = get_model("Promotion")
        rules = await (
            Promotion.filter(trigger="Earned by Ordering", state="Active", active=True)
            .prefetch_related("products", "categories", "earned_products", "earned_categories")
            .all()
        )
        if not rules:
            return

        await self.fetch_related("lines", "contact", "company")
        lines = await self.discount_lines()
        today = await company_today(self.company_id)
        for rule in rules:
            if not rule.is_live(today):
                continue
            if rule.company_id and self.company_id and rule.company_id != self.company_id:
                continue
            # `qualifies_for` judges the order a discount is APPLIED to. Earning is a
            # different question about a different order, measured over its own scope:
            # "spend 500 on furniture" counts the furniture, not the whole basket.
            if not await rule.earned_by(self, lines):
                continue
            await rule.issue_coupon(self)

    async def _process_gift_card_payments(self):
        """Draw each tendered gift card down by what it paid, on confirmation."""
        await self.fetch_related("applied_gift_cards")

        if not self.applied_gift_cards:
            return

        for application in self.applied_gift_cards:
            await application.fetch_related("gift_card")
            if application.gift_card and application.amount and not application.payment_id:
                await application.gift_card.use_balance(
                    amount=application.amount,
                    order=self,
                    description=f"Payment for order {self.name}",
                )
                await application.record_payment()

    async def _generate_gift_cards(self):
        """Mint a card for every gift-card product sold on this order."""
        await self.fetch_related("lines")

        GiftCard = get_model("GiftCard")

        for line in self.lines or []:
            if line.display_type != "Product":
                continue

            await line.fetch_related("product_variant")
            if await GiftCard.sells_a_card(line.product_variant):
                # Once per line: a re-confirmed order must not mint the cards again.
                if await GiftCard.filter(source_line=line.id).exists():
                    continue
                # One card per unit ordered — each is a separate instrument worth ONE unit.
                await self.fetch_related("currency")
                rounding = self.currency.rounding if self.currency else 0.01
                for amount in GiftCard.unit_values(line.subtotal, line.quantity, rounding):
                    await GiftCard.create_gift_card_from_order_line(line, amount)

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_apply_coupon_wizard(self):
        """Open the wizard to apply a discount coupon or gift card code."""
        if self.state not in ("Quote", "Sent"):
            raise UserError("Coupons can only be applied to draft orders.")

        return {
            "type": "wizard",
            "model": "ApplyCouponWizard",
            "title": "Apply Coupon / Gift Card",
            "ctx": {
                "active_id": self.id,
                "default_order": self.id,
            },
        }

    async def action_apply_coupon(self, code: str):
        """Apply a typed code to the order.

        One entry box, two things behind it: a promotion redeemed by code reduces the
        order, a gift card pays part of it. They are separate models now, so the code is
        looked for in both — the customer holding the card should not have to know which
        kind of thing they were given.
        """
        if self.state not in ("Quote", "Sent"):
            raise UserError(t("Codes can only be applied to draft orders."))

        Promotion = get_model("Promotion")
        GiftCard = get_model("GiftCard")
        code = code.strip()

        await self.fetch_related("contact")

        promotion = await Promotion.filter(code__iexact=code, active=True).first()
        if promotion:
            return await self._apply_promotion_code(promotion, code)

        IssuedCoupon = get_model("IssuedCoupon")
        issued = await IssuedCoupon.filter(code__iexact=code).first()
        if issued:
            return await self._apply_issued_coupon(issued, code)

        gift_card = await GiftCard.filter(code__iexact=code, active=True).first()
        if gift_card:
            return await self._apply_gift_card(gift_card, code)

        raise UserError(t("Invalid code."))

    async def _apply_promotion_code(self, promotion, code: str):
        """Redeem a promotion by its code."""
        # An automatic promotion carries a code only as its reference. Redeeming it here
        # would apply it a second time, on top of the discount it already contributes.
        if promotion.trigger == "Automatic":
            raise UserError(
                t("'{code}' applies on its own — it is a promotion, not a code to enter.", code=promotion.code)
            )

        is_valid, error = await promotion.is_valid(self, self.contact)
        if not is_valid:
            raise UserError(error)

        if self.promotion:
            raise UserError(t("A coupon is already applied. Remove it first."))

        # A discount needs order value to apply to — refuse on an empty/zero order
        # rather than silently attaching something that discounts nothing.
        if not self.subtotal or self.subtotal <= 0:
            raise UserError(t("Add products to the order before applying a coupon."))

        await self.update(promotion=promotion)
        return {
            "type": "notify",
            "color": "green",
            "message": t("Coupon '{code}' applied.", code=code),
        }

    async def _apply_issued_coupon(self, issued, code: str):
        """Redeem a coupon that was handed to a customer.

        The coupon grants a promotion; the order carries both — the promotion for the
        arithmetic, and the coupon so confirmation knows which one to spend.
        """
        is_valid, error = await issued.is_valid(self.contact)
        if not is_valid:
            raise UserError(error)

        await issued.fetch_related("promotion")
        granted = issued.promotion
        if not granted:
            raise UserError(t("This coupon no longer grants anything."))

        is_valid, error = await granted.is_valid(self, self.contact)
        if not is_valid:
            raise UserError(error)

        if self.promotion:
            raise UserError(t("A coupon is already applied. Remove it first."))
        if not self.subtotal or self.subtotal <= 0:
            raise UserError(t("Add products to the order before applying a coupon."))

        await self.update(promotion=granted, issued_coupon=issued)
        return {
            "type": "notify",
            "color": "green",
            "message": t("Coupon '{code}' applied.", code=code),
        }

    async def _apply_gift_card(self, gift_card, code: str):
        """Tender a gift card against the order."""
        is_valid, error = await gift_card.is_valid(contact=self.contact)
        if not is_valid:
            raise UserError(error)

        SaleOrderGiftCard = get_model("SaleOrderGiftCard")

        await gift_card.fetch_related("currency")
        await self.fetch_related("currency")
        if gift_card.currency and self.currency and gift_card.currency.id != self.currency.id:
            raise UserError(t("Gift card currency does not match order currency."))

        await self.fetch_related("applied_gift_cards")
        for application in self.applied_gift_cards or []:
            await application.fetch_related("gift_card")
            if application.gift_card and application.gift_card.id == gift_card.id:
                raise UserError(t("This gift card is already applied to this order."))

        remaining = (self.total) - (self.gift_card_amount)
        usable = await gift_card.get_usable_amount(remaining)
        if usable <= 0:
            raise UserError(t("No amount to apply from this gift card."))

        await SaleOrderGiftCard.create(
            order=self,
            gift_card=gift_card,
            amount=usable,
            company=self.company,
        )
        return {
            "type": "notify",
            "color": "green",
            "message": t("Gift card applied — {amount} off the amount due.", amount=usable),
        }

    async def action_remove_discount_coupon(self):
        """Take the redeemed promotion back off the order."""
        if self.state not in ("Quote", "Sent"):
            raise UserError(t("Coupons can only be removed from draft orders."))

        await self.update(promotion=None, issued_coupon=None)

    async def action_remove_gift_card_wizard(self):
        """Ask which applied gift card to take off this quote."""
        if self.state not in ("Quote", "Sent"):
            raise UserError(t("Gift cards can only be removed from draft orders."))
        await self.fetch_related("applied_gift_cards")
        applied = self.applied_gift_cards or []
        ctx = {"active_id": self.id, "default_order": self.id}
        if len(applied) == 1:
            ctx["default_gift_card"] = applied[0].gift_card_id
        return {
            "type": "wizard",
            "model": "RemoveGiftCardWizard",
            "title": t("Remove Gift Card"),
            "ctx": ctx,
        }

    async def action_remove_gift_card(self, gift_card_id: int):
        """Take a tendered gift card back off the order."""
        if self.state not in ("Quote", "Sent"):
            raise UserError(t("Gift cards can only be removed from draft orders."))

        SaleOrderGiftCard = get_model("SaleOrderGiftCard")
        application = await SaleOrderGiftCard.filter(
            order=self,
            gift_card__id=gift_card_id,
        ).first()

        if application:
            await SaleOrderGiftCard.delete([application])
