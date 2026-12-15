# SPDX-License-Identifier: Apache-2.0
"""Promotions, gift cards and loyalty at the Point of Sale — the promotions bridge.

Base POS carries no promotion/loyalty awareness; this module re-adds the fields and
fills the base seams (`_add_tender_from_payload`, `_line_taxes`, `_on_pos_finalized`).
"""

import uuid as uuid_lib

from fullfinity.engine.base import *
from fullfinity.modules.promotions.models._allocation import allocate_rounded
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import round_float

from fullfinity.modules.pos.models._receipt_blocks import build_barcode_block


class PromotionUsagePos(Model):
    __inherit__ = "PromotionUsage"

    # The other half of "where was this redeemed". A usage carries either an order or a
    # till sale; reporting that could only see orders showed a promotion running in shops
    # as unused.
    pos_sale = ManyToOne(
        "PosSale",
        related_name="promotion_usages",
        on_delete="CASCADE",
        description="Register Sale",
    )


class IssuedCouponPos(Model):
    """Where a coupon earned at the till came from.

    `IssuedCoupon.source_order` points at a SaleOrder, and a register sale is not one.
    Without this a coupon earned at the till has no traceable origin, and re-finalizing
    the same sale would mint another — the sales-order path keys idempotency on its own
    source, and the register needs the same handle.
    """

    __inherit__ = "IssuedCoupon"

    source_pos_sale = ManyToOne(
        "PosSale",
        related_name="issued_coupons",
        on_delete="SET NULL",
        description="Earned On (Register)",
    )


class GiftCardPos(Model):
    """Which register line sold this card. One line can sell several (one card per unit),
    so the card points at the line rather than the line at one card."""

    __inherit__ = "GiftCard"

    pos_sale_line = ManyToOne(
        "PosSaleLine",
        related_name="gift_cards_sold",
        on_delete="SET NULL",
        description="Sold On (Register)",
    )


class PosSalePromotions(Model):
    __inherit__ = "PosSale"

    async def add_line(self, product_variant, qty=1.0, unit_price=None, discount=0.0, lot=None,
                       no_variant_values=None, custom_values=None):
        """A product flagged Gift Card sells a gift card here exactly as it does on an order.

        Rung up at the register it used to be an ordinary taxed line: the customer paid for a
        card that was never created, and the amount was booked as revenue rather than the
        liability it is. The line is now marked to mint one card per unit on finalize (and is
        tax-free, its tax deferring to redemption — `_line_taxes`)."""
        line = await super().add_line(
            product_variant, qty=qty, unit_price=unit_price, discount=discount, lot=lot,
            no_variant_values=no_variant_values, custom_values=custom_values,
        )
        if await get_model("GiftCard").sells_a_card(product_variant):
            await line.update(creates_gift_card=True)
        return line

    promotion = ManyToOne("Promotion", related_name="pos_applied_sales", on_delete="SET NULL", description="Coupon")

    # The same shape the sales order carries: an AMOUNT, computed by the one discount
    # engine. Replaces converting every discount into a percentage of the whole sale,
    # which could not express a scoped or buy-X-get-Y promotion and rounded a fixed
    # amount into drift.
    # RECORDED, not recomputed. What a sale gave away is a fact about the moment it was
    # rung — a stored calculated field re-derived it from today's live promotions, so a
    # sale from last Tuesday changed its own total when a promotion expired, and a sale
    # rung offline at list price was silently discounted on sync while the drawer held
    # the full amount. The till decides; `apply_document_discounts()` is what writes it.
    promotion_discount = Monetary(
        default=0.0,
        description="Promotions",
        currency_field="currency",
    )

    async def discount_lines(self):
        """This sale's lines, in the words the discount engine speaks."""
        from fullfinity.modules.promotions.models._discount_line import DiscountLine

        await self.fetch_related(
            "lines",
            "lines__product_variant",
            "lines__product_variant__product",
            "lines__product_variant__product__category",
        )
        out = []
        for line in self.lines or []:
            variant = line.product_variant
            out.append(DiscountLine(
                id=line.id,
                unit_price=line.unit_price * (1 - line.discount / 100),
                quantity=float(line.qty),
                subtotal=line.subtotal,
                product=variant.product if variant else None,
            ))
        return out

    async def apply_document_discounts(self):
        """Work out and RECORD what the promotions covering this sale take off it — the
        amount, and how it spreads over the lines (each line is then taxed on what is
        left of it: tax is charged on what the customer pays).

        Called at the moment the sale is priced — the server quote the register asks for
        before it shows an amount due — and never again. Anything that recomputes it
        afterwards is rewriting history: see `promotion_discount`.

        Reads the candidate promotions ONCE for the whole set, like the sales order's —
        a register syncing a batch of sales must not cost a query per sale.
        """
        # Elevated: whoever rings the sale (a Cashier) prices it but does not read the
        # promotions catalogue — its rules, eligible products, the redeemed coupon. Read as
        # them, every sale on an install with promotions was refused at the quote.
        with elevate():
            Promotion = get_model("Promotion")
            automatic = await (
                Promotion.filter(trigger="Automatic", state="Active", active=True)
                .prefetch_related("products", "categories", "reward_products", "reward_categories")
                .all()
            )
            today = await company_today(self.company_id)
            live = [p for p in automatic if p.is_live(today)]

            await self.fetch_related("promotion", "currency")
            for record in self:
                rounding = record.currency.rounding if record.currency else 0.01
                lines = await record.discount_lines()
                nets = {line.id: line.subtotal for line in lines}
                subtotal = sum(nets.values())
                # A refund carries a NEGATIVE subtotal and has nothing to discount. Without
                # this the cap below returned that negative figure as the "discount", which
                # the totals then subtracted — turning a -40 refund into a 0 due and failing
                # as "underpaid: paid -40.0, due 0.0".
                if subtotal <= 0:
                    await record._store_document_discount({}, rounding)
                    continue
                # A redeemed coupon, plus every automatic promotion that qualifies — each
                # line giving up no more than its net, the coupon first.
                spread = {}
                if record.promotion:
                    for line_id, amount in (await record.promotion.allocate_discount(record)).items():
                        spread[line_id] = min(amount, max(0.0, nets.get(line_id, 0.0)))
                for promotion in live:
                    if not await promotion.qualifies_for(record, subtotal):
                        continue
                    for line_id, amount in (await promotion.allocate_discount(record)).items():
                        room = max(0.0, nets.get(line_id, 0.0) - spread.get(line_id, 0.0))
                        spread[line_id] = spread.get(line_id, 0.0) + min(amount, room)
                await record._store_document_discount(spread, rounding)

    async def _store_document_discount(self, spread: dict, rounding: float, total=None):
        """Record the discount and its per-line shares, rounded so the shares sum to the
        recorded amount exactly (`allocate_rounded`)."""
        if total is None:
            total = round_float(sum(spread.values()), rounding=rounding)
        shares = allocate_rounded(spread, total, rounding) if total > 0 else {}
        await self.update(promotion_discount=total if shares else 0.0)
        await self.set_document_discount_shares({int(k): v for k, v in shares.items()})

    # Re-declare the base compute's dependency set so the total follows the promotion
    # discount. A stored field the base never declared cannot retrigger it.
    @Model.calculate(
        "lines", "lines__subtotal", "lines__tax_amount", "lines__total",
        "currency", "register", "promotion_discount",
    )
    async def calc_amounts(self):
        await self._recompute_sale_amounts()

    async def record_document_discount(self, amount: float, shares=None):
        """Store what the till granted, without re-pricing it.

        The offline path rings a sale, takes the money and forwards it later; by then the
        promotion catalogue may say something different, and the customer's receipt and
        the drawer already say what they say. So the till's `shares` — how it spread the
        discount and taxed each line — are kept as given. A till that sends only the
        amount has it spread the way the engine would weigh these lines today, falling
        back to their nets. Capped at the sale's own subtotal so a bad payload cannot
        drive a total negative.
        """
        await self.fetch_related("currency", "promotion")
        rounding = self.currency.rounding if self.currency else 0.01
        lines = await self.discount_lines()
        nets = {line.id: line.subtotal for line in lines}
        subtotal = sum(nets.values())
        if subtotal <= 0 or amount <= 0:
            await self._store_document_discount({}, rounding)
            return None
        total = round_float(min(amount, subtotal), rounding=rounding)
        if shares:
            weights = {line_id: max(0.0, share) for line_id, share in shares.items()}
        else:
            weights = {}
            if self.promotion:
                weights = await self.promotion.allocate_discount(self)
            if not sum(weights.values()):
                weights = {line_id: max(0.0, net) for line_id, net in nets.items()}
        await self._store_document_discount(weights, rounding, total=total)
        return None

    async def refund_from(cls, original, session=None, line_qtys=None):
        """A refund gives back the promotion it was sold under: its lines carry their
        share (PosSale.refund_from), and the refund's own discount is their sum."""
        refund = await super().refund_from(original, session=session, line_qtys=line_qtys)
        await refund.fetch_related("lines")
        given_back = sum(line.document_discount for line in (refund.lines or []))
        if given_back:
            await refund.update(promotion_discount=given_back)
        return refund

    async def get_additional_discounts(self) -> float:
        return self.promotion_discount

    async def _record_promotion_usage(self):
        """Log this sale's redemption, so a promotion's performance counts the till.

        Only the code that was ENTERED is logged, not every automatic promotion that
        happened to apply: a usage is a redemption, and the per-customer and total limits
        that read this log are limits on codes people present. Automatic discounts are
        measured through what they took off the sales themselves.

        Idempotent on the sale — finalize can be reached twice by a retried sync, and a
        double-logged redemption would burn a customer's one allowed use.
        """
        await self.fetch_related("promotion", "customer", "currency")
        if not self.promotion or (self.promotion_discount) <= 0:
            return None

        PromotionUsage = get_model("PromotionUsage")
        if await PromotionUsage.filter(pos_sale=self.id).exists():
            return None

        # The cashier holds no promotions ACL — the same elevation the gift-card mint uses.
        with elevate():
            await PromotionUsage.create(
                promotion=self.promotion_id,
                pos_sale=self.id,
                contact=self.customer_id,
                discount_amount=await self.promotion.in_own_currency(self.promotion_discount, self),
                company=self.company_id,
            )
        return None

    async def _issue_earned_coupons(self):
        """Hand out the coupons this sale earned.

        The same rules the web store and the back office evaluate — spending 500 at the
        till has to earn what spending 500 online earns, or the same promotion means two
        different things depending on where the customer stood.
        """
        Promotion = get_model("Promotion")
        IssuedCoupon = get_model("IssuedCoupon")

        rules = await (
            Promotion.filter(trigger="Earned by Ordering", state="Active", active=True)
            .prefetch_related("earned_products", "earned_categories")
            .all()
        )
        if not rules:
            return

        await self.fetch_related("customer")
        lines = await self.discount_lines()
        today = await company_today(self.company_id)
        for rule in rules:
            if not rule.is_live(today):
                continue
            if not await rule.earned_by(self, lines):
                continue
            # One per (rule, sale) — finalizing twice must not mint a second.
            already = await IssuedCoupon.filter(issued_from=rule.id, source_pos_sale=self.id).first()
            if already:
                continue
            coupon = await rule.issue_coupon(contact=self.customer)
            if coupon:
                await coupon.update(source_pos_sale=self)

    async def _totals(self):
        """Name the promotion on the register, or the figures do not add up.

        Base POS reports subtotal, tax and total. With a promotion applied the total is
        lower than subtotal + tax by an amount nothing on screen accounts for — the
        cashier cannot answer "why is it 90?" and the customer is owed the reason.
        """
        data = await super()._totals()
        data["promotion_discount"] = float(self.promotion_discount)
        return data

    async def _receipt_blocks(self):
        """Print the coupons this sale earned onto the slip.

        Minting a code and never telling the customer is the same as not minting one — it
        expires unused and the promotion did nothing. The web store and the sales order
        both say so on the document; the till had no equivalent, so a shop customer was
        the only one never told.

        Read from the ISSUED rows, not recomputed: a reprint has to show the same codes,
        and re-evaluating the rules on a later day would produce different ones (or none).
        The code is printed as a barcode as well as text so it can be scanned straight
        back in at the till rather than typed off a curling till roll.
        """
        blocks = await super()._receipt_blocks()
        # Elevated: these are the codes THIS sale issued, printed for the customer it was
        # rung for. The Cashier printing the receipt reads no coupons or gift cards.
        with elevate():
            return await self._promotion_receipt_blocks(blocks)

    async def _promotion_receipt_blocks(self, blocks):
        blocks.extend(await self._gift_card_blocks())

        IssuedCoupon = get_model("IssuedCoupon")
        issued = await IssuedCoupon.filter(source_pos_sale=self.id).order_by("id ASC").all()
        if not issued:
            return blocks

        blocks.append({"kind": "divider", "region": "footer"})
        blocks.append({
            "kind": "text", "region": "footer", "bold": True, "size": "md",
            "text": t("Your reward") if len(issued) == 1 else t("Your rewards"),
        })
        for coupon in issued:
            await coupon.fetch_related("promotion")
            promotion = coupon.promotion
            if promotion:
                blocks.append({
                    "kind": "text", "region": "footer",
                    "text": await promotion.offer_summary(self),
                })
            blocks.append({
                "kind": "text", "region": "footer", "bold": True, "size": "md",
                "text": coupon.code,
            })
            # A scannable form of the same code. `build_barcode_block` returns None when the
            # payload cannot be encoded, and a receipt still has to print — the text above
            # is the fallback, and the customer can always read it out.
            barcode_block = build_barcode_block(
                coupon.code, symbology="Code128", region="footer", min_mm=25
            )
            if barcode_block:
                blocks.append(barcode_block)
            if coupon.valid_until:
                blocks.append({
                    "kind": "text", "region": "footer",
                    "text": t("Valid until {date}", date=readable_date(coupon.valid_until)),
                })
            if promotion and promotion.min_order_amount:
                minimum = await promotion.in_currency_of(promotion.min_order_amount, self)
                if minimum is not None:
                    await self.fetch_related("currency")
                    blocks.append({
                        "kind": "text", "region": "footer",
                        "text": t("Minimum spend {amount}", amount=format_monetary(minimum, self.currency, locale=await ambient_number_locale())),
                    })
        return blocks

    async def _gift_card_blocks(self):
        """The codes of the gift cards this sale sold. A card whose code the buyer never sees
        cannot be spent — the slip is the only thing they take away."""
        cards = await get_model("GiftCard").filter(pos_sale_line__sale=self.id).order_by("id ASC").all()
        if not cards:
            return []
        await self.fetch_related("currency")
        blocks = [{"kind": "divider", "region": "footer"}]
        for card in cards:
            blocks.append({
                "kind": "text", "region": "footer",
                "text": t("Gift card {amount}", amount=format_monetary(card.initial_balance, self.currency, locale=await ambient_number_locale())),
            })
            blocks.append({"kind": "text", "region": "footer", "bold": True, "size": "md", "text": card.code})
            barcode_block = build_barcode_block(card.code, symbology="Code128", region="footer", min_mm=25)
            if barcode_block:
                blocks.append(barcode_block)
        return blocks

    async def _receipt(self):
        """Same on the printed receipt — a discount the customer received is theirs to see."""
        data = await super()._receipt()
        data["promotion_discount"] = float(self.promotion_discount)
        return data

    @Model.client_callable
    async def apply_coupon_by_uuid(cls, sale_uuid, code):
        """Redeem a code against the register's own draft and hand back the new totals.

        The till holds a sale UUID, never a row id — it mints one before the sale exists
        server-side so an interrupted or retried submit lands on the same sale. Returns
        the refreshed totals so the amount due changes with the same round trip the
        cashier already waited for.
        """
        sale = await cls.filter(uuid=sale_uuid).first()
        if not sale:
            raise MissingError(t("This sale is no longer open at the register."))
        if sale.state == "Done":
            raise UserError(t("This sale is already paid — a code cannot be added to it."))
        # The cashier reads no promotions; finding the code and pricing it is the register's.
        with elevate():
            sale = await sale.apply_coupon(code)
        return await sale._totals()

    async def apply_coupon(self, code):
        """Redeem a promotion code at the register.

        Every discount type works here now — scoped, buy-X-get-Y, fixed amount — because
        the register uses the same engine as a sales order rather than flattening the
        rule into a percentage off the whole sale.
        """
        Promotion = get_model("Promotion")
        IssuedCoupon = get_model("IssuedCoupon")

        promotion = await Promotion.filter(code=code, active=True).first()
        if promotion and promotion.trigger == "Automatic":
            raise UserError(t("'{code}' applies on its own — it is not a code to enter.", code=code))

        if not promotion:
            issued = await IssuedCoupon.filter(code=code).first()
            if not issued:
                raise UserError(t("Coupon '{code}' not found.", code=code))
            await self.fetch_related("customer")
            valid, reason = await issued.is_valid(self.customer)
            if not valid:
                raise UserError(t("Coupon '{code}' cannot be applied: {reason}", code=code, reason=reason))
            await issued.fetch_related("promotion")
            promotion = issued.promotion
            if not promotion:
                raise UserError(t("This coupon no longer grants anything."))

        await self.fetch_related("customer", "lines")
        # The sale goes along so the minimum spend is judged — without it a code with a
        # minimum applied to any basket at the till.
        valid, reason = await promotion.is_valid(self, self.customer)
        if not valid:
            raise UserError(t("Coupon '{code}' cannot be applied: {reason}", code=code, reason=reason))

        await self.update(promotion=promotion.id)
        # Re-price now. The discount is a recorded figure rather than a calculated one,
        # so entering a code has to say what it is worth — otherwise the cashier sees the
        # coupon accepted and the amount due unchanged.
        sale = await get_model("PosSale").filter(id=self.id).first()
        await sale.apply_document_discounts()
        return await get_model("PosSale").filter(id=self.id).first()

    async def add_gift_card_sale(self, amount):
        """Add a line that sells a new gift card for `amount` (tax-free; the GiftCard
        itself is minted on finalize)."""
        return await get_model("PosSaleLine").create(
            sale=self.id,
            description="Gift Card",
            qty=1,
            unit_price=amount,
            currency=self.currency_id,
            creates_gift_card=True,
        )

    async def add_tender(self, tender_type, amount, gift_card=None, offline_captured=False):
        return await get_model("PosTender").create(
            sale=self.id,
            tender_type=tender_type.id,
            amount=amount,
            currency=self.currency_id,
            gift_card=gift_card.id if gift_card else None,
            offline_captured=offline_captured,
        )

    async def _add_tender_from_payload(self, tender_type, payload):
        """Resolve a gift-card id from the payload onto the tender."""
        GiftCard = get_model("GiftCard")
        card_id = payload.get("gift_card_id") or payload.get("coupon_id")
        card = await GiftCard.filter(id=card_id).first() if card_id else None
        return await self.add_tender(
            tender_type,
            payload.get("amount", 0.0),
            gift_card=card,
            offline_captured=bool(payload.get("offline_captured")),
        )

    async def _on_pos_finalized(self):
        """Settle gift-card redemption + sale and loyalty earn/redeem on finalize.

        All of it runs as the register: the Cashier who completed the sale holds no rights
        on promotions, coupons, gift cards or loyalty, and every write here is a consequence
        of a sale they were entitled to complete. It used to be elevated piece by piece, and
        the pieces left out (earned coupons, usage) refused the sale outright.
        """
        with elevate():
            return await self._settle_promotions_on_finalize()

    async def _settle_promotions_on_finalize(self):
        # Gift-card tenders draw down the card balance (Usage transaction).
        # `lines` too: the gift-card loop below reads it, and an unfetched collection is
        # falsy — so the loop ran zero times and the sale finalized with no card issued,
        # silently, whenever the caller had not happened to fetch the lines already.
        await self.fetch_related("tenders", "tenders__tender_type", "tenders__gift_card", "lines", "currency")
        GiftCardTransaction = get_model("GiftCardTransaction")
        for tender in self.tenders or []:
            tt = tender.tender_type
            if not (tt and tt.kind == "Gift Card" and tender.gift_card):
                continue
            await tender.gift_card.fetch_related("transactions")
            balance = tender.gift_card.initial_balance + sum(
                tx.amount for tx in (tender.gift_card.transactions or [])
            )
            if (tender.amount) > balance + 1e-9:
                raise UserError(t("Gift card {code} balance {balance} is short of {amount}.", code=tender.gift_card.code, balance=balance, amount=tender.amount))
            # Redeeming a gift card writes a GiftCardTransaction; the cashier has no
            # promotions ACL — trusted side-effect of finalizing the sale, so elevate.
            with elevate():
                await GiftCardTransaction.create(
                    gift_card=tender.gift_card.id,
                    transaction_type="Usage",
                    amount=-tender.amount,
                    description=f"POS {self.name}",
                )

        # Sell gift cards: one card per unit, each worth that unit's share of the line — the
        # same rule a sales order follows. Idempotent on the line link (a re-finalized sale
        # mints nothing new).
        GiftCard = get_model("GiftCard")
        rounding = self.currency.rounding if self.currency else 0.01
        for line in self.lines or []:
            if not line.creates_gift_card or line.qty <= 0 or line.gift_card_id:
                continue
            units = max(1, int(round(line.qty)))
            shares = [round_float(line.total / units, rounding=rounding)] * units
            shares[-1] = round_float(line.total - sum(shares[:-1]), rounding=rounding)
            first = None
            for amount in shares:
                # Selling a gift card mints one; cashier has no promotions ACL — elevate.
                with elevate():
                    card = await GiftCard.create(
                        code=f"GC-{uuid_lib.uuid4().hex[:10].upper()}",
                        name=t("Gift Card - {sale}", sale=self.name),
                        initial_balance=amount,
                        state="Active",
                        active=True,
                        currency=self.currency_id,
                        company=self.company_id,
                        purchaser=self.customer_id,
                        pos_sale_line=line.id,
                        source="Sold",
                        activated_date=utc_now(),
                    )
                first = first or card
            await line.update(gift_card=first.id)

        await self._issue_earned_coupons()
        await self._record_promotion_usage()

        # Loyalty: redeem points tendered, then earn on the net spend. The points tendered
        # are booked as a sales discount in the close (PosTenderType._close_account).
        await self.fetch_related("register")
        # The SAME resolution the till used for its balance lookup before the sale — one
        # resolver, or the balance shown and the balance charged come from different
        # programmes.
        program = await get_model("LoyaltyProgram").resolve_for_company(self.company_id)
        # Points are somebody's. A points payment with no customer — or no programme to hold
        # points in — was accepted and redeemed nothing: goods paid for with points nobody
        # had. The register's button needs a customer, but a sale also arrives through the
        # offline queue and the API, so the rule is held here, where the points are spent.
        points_tendered = any(
            tender.tender_type and tender.tender_type.kind == "Loyalty" and tender.amount > 0
            for tender in (self.tenders or [])
        )
        if points_tendered and not (program and self.customer_id):
            raise UserError(t("Loyalty points can only pay for a sale with a customer who holds them."))
        if program and self.customer_id:
            LoyaltyCard = get_model("LoyaltyCard")
            card = await LoyaltyCard.for_contact(self.customer_id, program)
            for tender in self.tenders or []:
                tt = tender.tender_type
                if tt and tt.kind == "Loyalty" and (tender.amount) > 0:
                    await card.redeem(
                        program.points_for_value(tender.amount), reference=f"POS {self.name}",
                        contact=self.customer_id,
                    )
            earned = program.earned_for(self.subtotal)
            if earned > 0:
                await card.earn(earned, reference=f"POS {self.name}", contact=self.customer_id)


class PosSaleLinePromotions(Model):
    __inherit__ = "PosSaleLine"

    creates_gift_card = Boolean(default=False, description="Sells a Gift Card")
    gift_card = ManyToOne("GiftCard", related_name="pos_sold_lines", on_delete="SET NULL", description="Gift Card Sold")

    @Model.calculate(
        "qty", "unit_price", "discount", "taxes", "sale__order_discount_pct", "document_discount",
        "creates_gift_card",
    )
    async def calc_line(self):
        for record in self:
            await record._calc_line_core()

    async def _line_taxes(self):
        """A gift-card-sale line is tax-free (tax defers to redemption)."""
        return [] if self.creates_gift_card else list(self.taxes or [])

    def _sells_gift_card(self):
        return bool(self.creates_gift_card)


class PosTenderPromotions(Model):
    __inherit__ = "PosTender"

    gift_card = ManyToOne("GiftCard", related_name="pos_tenders", on_delete="SET NULL", description="Gift Card")
