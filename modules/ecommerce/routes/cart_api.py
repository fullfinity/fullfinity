"""
Cart API - REST endpoints for shopping cart operations.

The cart IS a SaleOrder quote with origin='Ecommerce'. Cart items are SaleOrderLines.
Session tracking via 'cart_session' cookie for guest users.
"""

import uuid
from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import env_ctx, elevate, get_model
from fullfinity.engine.controller import Controller, route


class EcommerceCartController(Controller):
    """Cart REST API for the ecommerce storefront."""

    __inherit__ = "web"

    def _get_session_id(self, request: Request):
        """Get or generate cart session ID."""
        return request.cookies.get("cart_session")

    def _set_session_cookie(self, response, session_id):
        """Set cart session cookie on response."""
        response.set_cookie(
            "cart_session",
            session_id,
            max_age=60 * 60 * 24 * 30,  # 30 days
            httponly=True,
            samesite="lax",
        )
        return response

    async def _get_cart(self, request: Request):
        """Get current cart for the request (by session or logged-in user)."""
        env = env_ctx.get()
        SaleOrder = get_model("SaleOrder")

        session_id = self._get_session_id(request)
        contact = None

        # Check if user is logged in
        user = env.user
        if user:
            await user.fetch_related("contact")
            contact = user.contact

        website = await self._get_website_for_request(request)
        cart = await SaleOrder.get_or_create_cart(
            session_id=session_id,
            contact=contact,
            website=website,
        )
        return cart, session_id

    def _cart_to_json(self, cart, lines=None, currency_symbol="$"):
        """Serialize cart to JSON-safe dict."""
        items = []
        for line in lines or cart.lines or []:
            variant = line.product_variant
            items.append(
                {
                    "id": line.id,
                    "product_variant_id": variant.id,
                    "description": line.description or "",
                    "quantity": line.quantity or 0,
                    "unit_price": float(line.unit_price or 0),
                    "discount": float(line.discount or 0),
                    "subtotal": float(line.subtotal or 0),
                    "display_type": line.display_type or "Product",
                }
            )

        return {
            "id": cart.id,
            "item_count": len([i for i in items if i["display_type"] == "Product"]),
            "lines": items,
            "untaxed_total": float(cart.subtotal or 0),
            "discount_total": float(cart.total_discount or 0),
            "tax_total": float(cart.total_tax or 0),
            "total": float(cart.total or 0),
            "coupon_code": cart.discount_coupon.code if cart.discount_coupon else None,
            "currency_symbol": currency_symbol,
        }

    @route("/shop/api/cart", methods=["GET"], auth="public")
    async def cart_get(self, request: Request):
        """Get current cart state."""
        with elevate():
            cart, session_id = await self._get_cart(request)
            await cart.fetch_related("lines", "lines__product_variant", "discount_coupon")

            website = await self._get_website_for_request(request)
            currency_symbol = await self._get_currency_symbol(website)
            data = self._cart_to_json(cart, currency_symbol=currency_symbol)
            response = JSONResponse(content=data)

            if not self._get_session_id(request):
                new_session = str(uuid.uuid4())
                self._set_session_cookie(response, new_session)

            return response

    @route("/shop/api/cart/add", methods=["POST"], auth="public")
    async def cart_add(self, request: Request):
        """Add item to cart."""
        body = await request.json()
        variant_id = body.get("variant_id")
        quantity = body.get("quantity", 1)

        if not variant_id:
            return JSONResponse(
                content={"error": "variant_id is required"},
                status_code=400,
            )

        with elevate():
            env = env_ctx.get()
            SaleOrderLine = get_model("SaleOrderLine")
            ProductVariant = get_model("ProductVariant")
            Pricelist = get_model("Pricelist")

            # Ensure session cookie
            session_id = self._get_session_id(request)
            new_session = None
            if not session_id:
                session_id = str(uuid.uuid4())
                new_session = session_id

            cart, _ = await self._get_cart(request)

            # Check if variant already in cart
            await cart.fetch_related("lines__product_variant")
            existing_line = None
            for line in cart.lines or []:
                if line.product_variant and line.product_variant.id == variant_id:
                    existing_line = line
                    break

            # Resolve the variant once and enforce availability before mutating
            # the cart. `website_available` is stock-agnostic (applies to digital
            # goods too); quantity/stock enforcement is layered on by the
            # ecommerce_inventory bridge via check_cart_availability().
            variant = await ProductVariant.filter(id=variant_id).first()
            if not variant:
                return JSONResponse(
                    content={"error": "Product not found"},
                    status_code=404,
                )
            if not variant.website_available:
                return JSONResponse(
                    content={"error": "This product is not available for purchase."},
                    status_code=409,
                )
            desired_qty = ((existing_line.quantity or 0) if existing_line else 0) + quantity
            availability_error = await variant.check_cart_availability(desired_qty)
            if availability_error:
                return JSONResponse(
                    content={"error": availability_error},
                    status_code=409,
                )

            if existing_line:
                new_qty = (existing_line.quantity or 0) + quantity
                await existing_line.update(quantity=new_qty)
            else:
                # Get price from pricelist
                unit_price = variant.get_sale_price()
                if cart.pricelist:
                    await cart.fetch_related("pricelist")
                    unit_price = await cart.pricelist.get_product_price(variant, quantity)

                # Get description
                description = variant.sale_description or variant.name

                # Create line
                await SaleOrderLine.create(
                    order=cart.id,
                    product_variant=variant_id,
                    description=description,
                    quantity=quantity,
                    unit_price=unit_price,
                )

            # Update session on cart if new
            if new_session and not cart.ecommerce_session_id:
                await cart.update(ecommerce_session_id=new_session)

            # Reload cart
            await cart.fetch_related("lines", "lines__product_variant", "discount_coupon")
            data = self._cart_to_json(cart)

            response = JSONResponse(content=data)
            if new_session:
                self._set_session_cookie(response, new_session)
            return response

    @route("/shop/api/cart/update", methods=["POST"], auth="public")
    async def cart_update(self, request: Request):
        """Update item quantity in cart."""
        body = await request.json()
        line_id = body.get("line_id")
        quantity = body.get("quantity", 1)

        if not line_id:
            return JSONResponse(
                content={"error": "line_id is required"},
                status_code=400,
            )

        with elevate():
            env = env_ctx.get()
            SaleOrderLine = get_model("SaleOrderLine")

            cart, _ = await self._get_cart(request)

            line = await SaleOrderLine.filter(id=line_id, order=cart.id).first()
            if not line:
                return JSONResponse(
                    content={"error": "Cart item not found"},
                    status_code=404,
                )

            if quantity <= 0:
                await line.delete()
            else:
                await line.update(quantity=quantity)

            await cart.fetch_related("lines", "lines__product_variant", "discount_coupon")
            return JSONResponse(content=self._cart_to_json(cart))

    @route("/shop/api/cart/remove", methods=["POST"], auth="public")
    async def cart_remove(self, request: Request):
        """Remove item from cart."""
        body = await request.json()
        line_id = body.get("line_id")

        if not line_id:
            return JSONResponse(
                content={"error": "line_id is required"},
                status_code=400,
            )

        with elevate():
            env = env_ctx.get()
            SaleOrderLine = get_model("SaleOrderLine")

            cart, _ = await self._get_cart(request)

            line = await SaleOrderLine.filter(id=line_id, order=cart.id).first()
            if not line:
                return JSONResponse(
                    content={"error": "Cart item not found"},
                    status_code=404,
                )

            await line.delete()

            await cart.fetch_related("lines", "lines__product_variant", "discount_coupon")
            return JSONResponse(content=self._cart_to_json(cart))

    @route("/shop/api/cart/coupon", methods=["POST"], auth="public")
    async def cart_apply_coupon(self, request: Request):
        """Apply coupon code to cart."""
        body = await request.json()
        code = body.get("code", "").strip()

        if not code:
            return JSONResponse(
                content={"error": "Coupon code is required"},
                status_code=400,
            )

        with elevate():
            cart, _ = await self._get_cart(request)

            try:
                await cart.action_apply_coupon(code=code)
            except Exception as e:
                return JSONResponse(
                    content={"error": str(e)},
                    status_code=400,
                )

            await cart.fetch_related("lines", "lines__product_variant", "discount_coupon")
            return JSONResponse(content=self._cart_to_json(cart))

    @route("/shop/api/cart/coupon/remove", methods=["POST"], auth="public")
    async def cart_remove_coupon(self, request: Request):
        """Remove applied coupon from cart."""
        with elevate():
            cart, _ = await self._get_cart(request)

            try:
                await cart.action_remove_discount_coupon()
            except Exception:
                pass

            await cart.fetch_related("lines", "lines__product_variant", "discount_coupon")
            return JSONResponse(content=self._cart_to_json(cart))

    @route("/shop/api/cart/shipping-options", methods=["GET"], auth="public")
    async def cart_shipping_options(self, request: Request):
        """Get available shipping methods."""
        with elevate():
            env = env_ctx.get()
            ShippingMethod = get_model("ShippingMethod")

            methods = await ShippingMethod.filter(active=True).order_by("sequence ASC").all()

            result = []
            for m in methods:
                result.append(
                    {
                        "id": m.id,
                        "name": m.name,
                        "delivery_type": m.delivery_type,
                        "fixed_price": float(m.fixed_price or 0),
                    }
                )

            return JSONResponse(content={"methods": result})

    @route("/shop/api/cart/count", methods=["GET"], auth="public")
    async def cart_count(self, request: Request):
        """Get cart item count for header badge."""
        with elevate():
            try:
                cart, _ = await self._get_cart(request)
                await cart.fetch_related("lines")
                count = len([l for l in (cart.lines or []) if (l.display_type or "Product") == "Product"])
                return JSONResponse(content={"count": count})
            except Exception:
                return JSONResponse(content={"count": 0})

    @route("/shop/api/countries", methods=["GET"], auth="public")
    async def get_countries(self, request: Request):
        """Get list of all countries for address forms."""
        with elevate():
            Country = get_model("Country")
            countries = await Country.filter().order_by("name ASC").all()
            return JSONResponse(
                content={"countries": [{"id": c.id, "name": c.name, "code": c.code or ""} for c in countries]}
            )

    @route("/shop/api/countries/{country_id:int}/states", methods=["GET"], auth="public")
    async def get_country_states(self, request: Request, country_id: int):
        """Get states/provinces for a country."""
        with elevate():
            CountryState = get_model("CountryState")
            states = await CountryState.filter(country=country_id).order_by("name ASC").all()
            return JSONResponse(
                content={"states": [{"id": s.id, "name": s.name, "code": s.code or ""} for s in states]}
            )
