# SPDX-License-Identifier: Apache-2.0
"""Promotions, gift cards, and loyalty for the online store cart — the promotions bridge.

Base ecommerce serializes no coupon data and exposes no coupon endpoints; this
controller fills the `_cart_extra` seam and adds the discount-coupon, gift-card,
and loyalty endpoints. Gift cards and loyalty redemption close the online gap that
existed when these features lived only in POS.
"""


from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import UserError, elevate, get_model, t
from fullfinity.engine.context import env_ctx
from fullfinity.engine.controller import Controller, route


class EcommerceCartPromotionsController(Controller):
    """Adds coupon / gift-card / loyalty cart operations to the storefront API."""

    __inherit__ = "web"

    async def _loyalty_for_contact(self, contact, company_id=None):
        """The contact's loyalty balance on THIS company's programme (points + cash value),
        or None when there is no programme or no card yet.

        The programme is resolved first, and the card is then looked up ON it. This used to
        be `LoyaltyCard.filter(contact=…, active=True).first()` — an unconstrained first-row
        pick that was correct only while exactly one programme existed. With a second one
        (a new season, a reactivated predecessor) the storefront showed whichever card the
        database happened to return, so a customer could see a balance they had not earned
        here and miss the one they had.

        `company_id` comes from the cart where there is one; otherwise the storefront's own
        company is already pinned onto the environment by `apply_website_company`.
        """
        if not contact:
            return None
        program = await get_model("LoyaltyProgram").resolve_for_company(
            company_id or env_ctx.get().company_id
        )
        if not program:
            return None
        LoyaltyCard = get_model("LoyaltyCard")
        # Read-only: never create a card just because someone opened a cart.
        # The commercial entity's card — a shopper buying for their company sees, and
        # spends, the company's points.
        card = await LoyaltyCard.find_for_contact(contact, program)
        if not card:
            return None
        points = float(card.points)
        return {
            "card_id": card.id,
            "points": points,
            "value": float(program.value_of(points)),
            "min_redeem_points": float(program.min_redeem_points),
        }

    async def _cart_extra(self, cart):
        """Enrich the cart JSON with coupon, gift-card, and loyalty fields.

        `cart` is None for a visitor who has not started one. The keys still have to be
        there — the storefront reads them unconditionally — so answer with the empty
        values rather than reading a record that does not exist.
        """
        if cart is None:
            return {
                "coupon_code": None,
                "coupon_discount": 0.0,
                "gift_card_amount": 0.0,
                "amount_due": 0.0,
                "gift_cards": [],
                "loyalty": await self._loyalty_for_contact(await self._signed_in_contact()),
            }
        await cart.fetch_related("promotion", "applied_gift_cards", "contact")
        loyalty = await self._loyalty_for_contact(cart.contact, cart.company_id)
        return {
            "coupon_code": cart.promotion.code if cart.promotion else None,
            "coupon_discount": float(cart.coupon_discount),
            "gift_card_amount": float(cart.gift_card_amount),
            "amount_due": float(cart.amount_due),
            "gift_cards": [
                {"id": ac.gift_card_id, "amount": float(ac.amount)} for ac in (cart.applied_gift_cards or [])
            ],
            "loyalty": loyalty,
        }

    # --- Discount coupons (moved from base ecommerce) ---

    @route("/shop/api/cart/coupon", methods=["POST"], auth="public")
    async def cart_apply_coupon(self, request: Request):
        """Apply a discount coupon code to the cart."""
        body = await request.json()
        code = body.get("code", "").strip()
        if not code:
            return JSONResponse(content={"error": t("Enter a coupon code.")}, status_code=400)
        with elevate():
            cart, _ = await self._get_cart(request)
            if cart is None:
                return JSONResponse(content={"error": t("Your cart is empty.")}, status_code=400)
            try:
                await cart.action_apply_coupon(code=code)
            except Exception as e:
                return JSONResponse(content={"error": str(e)}, status_code=400)
            await cart.fetch_related("lines", "lines__product_variant")
            return JSONResponse(content=await self._cart_to_json(cart))

    @route("/shop/api/cart/coupon/remove", methods=["POST"], auth="public")
    async def cart_remove_coupon(self, request: Request):
        """Remove the applied discount coupon."""
        with elevate():
            cart, _ = await self._get_cart(request)
            if cart is None:
                return JSONResponse(content={"error": t("Your cart is empty.")}, status_code=400)
            try:
                await cart.action_remove_discount_coupon()
            except Exception:
                pass
            await cart.fetch_related("lines", "lines__product_variant")
            return JSONResponse(content=await self._cart_to_json(cart))

    # --- Gift cards (NEW online) ---

    @route("/shop/api/cart/gift-card", methods=["POST"], auth="public")
    async def cart_apply_gift_card(self, request: Request):
        """Redeem a gift card by code against the cart (reduces amount due)."""
        body = await request.json()
        code = body.get("code", "").strip()
        if not code:
            return JSONResponse(content={"error": t("Enter a gift card code.")}, status_code=400)
        with elevate():
            cart, _ = await self._get_cart(request)
            if cart is None:
                return JSONResponse(content={"error": t("Your cart is empty.")}, status_code=400)
            try:
                await cart.action_apply_coupon(code=code)
            except Exception as e:
                return JSONResponse(content={"error": str(e)}, status_code=400)
            await cart.fetch_related("lines", "lines__product_variant")
            return JSONResponse(content=await self._cart_to_json(cart))

    @route("/shop/api/cart/gift-card/remove", methods=["POST"], auth="public")
    async def cart_remove_gift_card(self, request: Request):
        """Remove a previously applied gift card from the cart."""
        body = await request.json()
        gift_card_id = body.get("gift_card_id") or body.get("coupon_id")
        if not gift_card_id:
            return JSONResponse(content={"error": "gift_card_id is required"}, status_code=400)
        with elevate():
            cart, _ = await self._get_cart(request)
            if cart is None:
                return JSONResponse(content={"error": t("Your cart is empty.")}, status_code=400)
            try:
                await cart.action_remove_gift_card(int(gift_card_id))
            except Exception as e:
                return JSONResponse(content={"error": str(e)}, status_code=400)
            await cart.fetch_related("lines", "lines__product_variant")
            return JSONResponse(content=await self._cart_to_json(cart))

    async def _redeem_loyalty_into_credit(self, cart, raw_points):
        """Spend `raw_points` of the cart customer's points on the cart — the same
        redemption the back office's Redeem Loyalty Points makes
        (SaleOrder.redeem_loyalty_points: points → store credit applied as a payment).
        Raises UserError for anything the shopper should be told."""
        await cart.fetch_related("contact")
        if not cart.contact:
            raise UserError(t("Sign in to redeem loyalty points."))
        return await cart.redeem_loyalty_points(raw_points)

    # --- Loyalty (NEW online) ---

    @route("/shop/api/cart/loyalty", methods=["GET"], auth="public")
    async def cart_loyalty(self, request: Request):
        """The logged-in customer's loyalty balance.

        Read from the SHOPPER, not from their cart: the balance is theirs whether or not
        they have started one, and resolving it through the cart meant a panel on the
        checkout page could not be drawn without an order existing first.
        """
        with elevate():
            loyalty = await self._loyalty_for_contact(await self._signed_in_contact())
            return JSONResponse(content={"loyalty": loyalty})

    @route("/shop/api/cart/loyalty/redeem", methods=["POST"], auth="public")
    async def cart_redeem_loyalty(self, request: Request):
        """Redeem loyalty points into a gift card and apply it to the cart.

        Points convert to store credit (a gift card) at the program's value,
        then that credit is applied as payment — reusing the gift-card machinery so
        loyalty reduces the amount due online exactly as it does at POS.
        """
        body = await request.json()
        with elevate():
            cart, _ = await self._get_cart(request)
            if cart is None:
                return JSONResponse(content={"error": t("Your cart is empty.")}, status_code=400)
            try:
                await self._redeem_loyalty_into_credit(cart, body.get("points"))
            except UserError as e:
                return JSONResponse(content={"error": str(e)}, status_code=400)
            await cart.fetch_related("lines", "lines__product_variant")
            return JSONResponse(content=await self._cart_to_json(cart))
