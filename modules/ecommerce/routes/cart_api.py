# SPDX-License-Identifier: Apache-2.0
"""
Cart API - REST endpoints for shopping cart operations.

The cart IS a SaleOrder quote with origin='Ecommerce'. Cart items are SaleOrderLines.
Session tracking via 'cart_session' cookie for guest users.
"""

import uuid
from fastapi import Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import UserError, elevate, get_model, t
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.template_compiler import currency_display_dict
from ._storefront import line_thumbnails, prices_visible, sign_in_url
from .shop import get_shop_currency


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

    def _ensure_session_id(self, request: Request):
        """The visitor's cart session, minting one when the browser has none.

        Returns `(session_id, new_session)`, where `new_session` is set only when the
        caller must put it on the response as a cookie. A guest cart is identified by
        nothing but this id, so it has to exist BEFORE the cart does: creating the cart
        first and cookieing afterwards left an order the next request could not find, and
        made a second one.
        """
        session_id = self._get_session_id(request)
        if session_id:
            return session_id, None
        session_id = str(uuid.uuid4())
        return session_id, session_id

    async def _get_cart(self, request: Request, create=False, session_id=None):
        """The cart for this request, or None when the visitor has never added anything.

        `create=True` belongs to the routes that CHANGE the cart. A read passes the
        default and renders the empty state: the header badge alone fires on every
        storefront page, so creating here minted an empty quotation per visitor — bots
        included — straight into the sales team's quotation list.

        The contact is resolved by `_signed_in_contact()` and is None for an anonymous
        visitor. Reading `env.user.contact` instead returned the shared guest user's own
        contact to EVERY visitor, and a cart is looked up by contact before session — so
        every anonymous shopper on the site was handed whichever guest cart was created
        last, complete with someone else's items.
        """
        SaleOrder = get_model("SaleOrder")

        if session_id is None:
            session_id = self._get_session_id(request)
        contact = await self._signed_in_contact()

        website = await self._get_website_for_request(request)
        cart = await SaleOrder.resolve_cart(
            session_id=session_id,
            contact=contact,
            website=website,
            create=create,
        )
        return cart, session_id

    async def _price_gate(self, request: Request):
        """Refuse cart work when this storefront hides prices from anonymous visitors.

        Every route below either returns prices or changes what the buyer will be charged,
        so the switch is enforced on all of them rather than only on the pages that draw
        the buttons — these are plain HTTP endpoints, reachable without the page.

        Returns a `JSONResponse` to send back, or None to carry on.
        """
        website = await self._get_website_for_request(request)
        if prices_visible(website, await self._is_signed_in()):
            return None
        return JSONResponse(
            content={
                "error": t("Please sign in to see prices and shop."),
                "sign_in_url": sign_in_url("/shop"),
            },
            status_code=403,
        )

    async def _cart_extra(self, cart):
        """Seam for add-ons to enrich the cart JSON. Base adds nothing; the
        ecommerce_promotions bridge adds coupon/gift-card/loyalty fields.

        `cart` is None for a visitor who has no cart yet — an override must answer with
        the same keys at their empty values rather than reading the record.
        """
        return {}

    async def _empty_cart_json(self, request):
        """The payload for a visitor who has no cart yet.

        Same shape as `_cart_to_json`, zeroed. The storefront draws its empty state from
        these very fields, so "no cart" is a cart with no lines — not an error, and not a
        reason to create one.
        """
        shop_currency = await get_shop_currency(await self._get_website_for_request(request))
        currency = currency_display_dict(shop_currency) if shop_currency else None
        data = {
            "id": None,
            "item_count": 0,
            "lines": [],
            "untaxed_total": 0.0,
            "delivery_label": "",
            "delivery_total": 0.0,
            "discount_total": 0.0,
            "tax_total": 0.0,
            "total": 0.0,
            "currency_symbol": (currency or {}).get("symbol") or "$",
            "currency": currency,
        }
        data.update(await self._cart_extra(None))
        return data

    async def _cart_to_json(self, cart, lines=None, currency_symbol=None, request=None):
        """Serialize cart to JSON-safe dict.

        The currency travels with the cart rather than being defaulted per caller: three of
        these routes used to fall back to a literal "$", so an EUR shop's live cart showed
        dollars the moment a customer changed a quantity. `currency` carries the full display
        shape (symbol side, decimals, grouping characters) so the island renders the amount
        exactly as the server-rendered page did.

        The relations every row needs are fetched here rather than at each call site: the
        same shape is served to the cart page, the mini-cart and the promotions bridge, and
        a caller that missed one produced rows with no picture and no unit."""
        await cart.fetch_related(
            "lines", "lines__uom", "lines__product_variant",
            # For the line's link back to what it is. A cart line is exactly where a
            # shopper asks "which one did I pick?", and the answer was a dead end.
            "lines__product_variant__product",
            # What the shopper actually CHOSE. Without it a basket holding the bamboo
            # desk and the walnut one shows the same name twice and the only thing
            # telling them apart is a thumbnail the size of a postage stamp.
            "lines__product_variant__attribute_values",
        )
        rows = lines or cart.lines or []
        images = await line_thumbnails(rows)
        items = []
        # Delivery is charged on a real order line — that is how it is priced, taxed and
        # invoiced — but it is NOT a product, and the summary must not present it as one.
        # Shown as a line it appeared among the goods with a broken-image placeholder, and
        # its charge was folded into "Subtotal", which should be goods only.
        delivery = {"label": "", "amount": 0.0}
        for line in rows:
            if line.is_shipping_line:
                delivery = {
                    "label": line.description or "",
                    "amount": float(line.subtotal),
                }
                continue
            variant = line.product_variant
            uom = line.uom
            items.append(
                {
                    "id": line.id,
                    # A section/note line carries no variant.
                    "product_variant_id": variant.id if variant else None,
                    "description": line.description or "",
                    # "Walnut", or "Walnut, 160×80" for a multi-attribute variant. Empty for a
                    # product with no options, where there is nothing to distinguish.
                    "variant_label": ", ".join(
                        value.translated("name")
                        for value in (variant.attribute_values or [])
                    ) if variant else "",
                    "quantity": line.quantity,
                    "unit_price": float(line.unit_price),
                    "discount": float(line.discount),
                    "subtotal": float(line.subtotal),
                    "display_type": line.display_type or "Product",
                    # Back to the product page. Empty for a section/note line, which is not a
                    # product and must not look clickable.
                    "url": (
                        f"/shop/product/{variant.product.website_slug or variant.product.id}"
                        if variant and variant.product
                        else ""
                    ),
                    # The picture the shopper clicked in the shop, and the unit the quantity
                    # is counted in (with the rounding step it is printed at).
                    "image": images.get(line.id) or "",
                    "uom": uom.translated("name") if uom else "",
                    "uom_rounding": float(uom.rounding) if uom and uom.rounding else None,
                }
            )

        # The CART's own currency, not the site's. The cart is denominated by the pricelist
        # it was created on — a customer on a negotiated EUR list, or a shopper who switched
        # currency in the header, holds a basket the storefront default knows nothing about.
        # Formatting it with the site currency printed EUR figures behind a "$", which is the
        # bug the thank-you page already avoided by reading the order's own currency.
        await cart.fetch_related("currency")
        currency = currency_display_dict(cart.currency) if cart.currency else None
        if currency is None and request is not None:
            currency = currency_display_dict(
                await get_shop_currency(await self._get_website_for_request(request))
            )

        data = {
            "id": cart.id,
            "item_count": len([i for i in items if i["display_type"] == "Product"]),
            "lines": items,
            # Goods only. `cart.subtotal` counts every line including delivery, so quoting it
            # as "Subtotal" beside a separate delivery row would state the carriage twice.
            "untaxed_total": float(cart.subtotal) - delivery["amount"],
            "delivery_label": delivery["label"],
            "delivery_total": delivery["amount"],
            "discount_total": float(cart.total_discount),
            "tax_total": float(cart.total_tax),
            "total": float(cart.total),
            # The cart's own currency first — a symbol the caller resolved from the site
            # would otherwise override the one the amounts are actually in.
            "currency_symbol": (currency or {}).get("symbol") or currency_symbol or "$",
            "currency": currency,
        }
        data.update(await self._cart_extra(cart))
        return data

    @route("/shop/api/cart", methods=["GET"], auth="public")
    async def cart_get(self, request: Request):
        """Get current cart state."""
        gate = await self._price_gate(request)
        if gate is not None:
            return gate

        with elevate():
            cart, _ = await self._get_cart(request)
            if cart is None:
                data = await self._empty_cart_json(request)
            else:
                await cart.fetch_related("lines", "lines__product_variant")
                website = await self._get_website_for_request(request)
                currency_symbol = await self._get_currency_symbol(website)
                data = await self._cart_to_json(
                    cart, currency_symbol=currency_symbol, request=request
                )
            response = JSONResponse(content=data)

            # The session is minted on the first page view, before there is anything to
            # put in it. That is deliberate: an add-to-cart that arrives without one has
            # no identity to key a guest cart by, and the shared placeholder contact is
            # every visitor's, so it would resolve to someone else's basket.
            if not self._get_session_id(request):
                self._set_session_cookie(response, str(uuid.uuid4()))

            return response

    @staticmethod
    def _positive_quantity(value):
        """The requested quantity as a positive number, or None when it is not one.

        A cart line's quantity is what the buyer is charged for, so a zero, negative or
        non-numeric one is refused rather than stored: a line of -5 is a credit the shop
        never offered.
        """
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number != number or number in (float("inf"), float("-inf")) or number <= 0:
            return None
        return int(number) if number.is_integer() else number

    @staticmethod
    def _storefront_may_materialize(product, lines, variant_values):
        """May a shopper's selection bring this variant row into being (or back)?

        A line's `create_variant` mode is the merchant's answer, and the storefront honours
        it rather than creating whatever a request names:

        - **Dynamic** — "created on demand at selection time": a selection carrying a
          Dynamic value is exactly the case the mode exists for.
        - **Always** — every allowed combination is generated up front, so one with no
          active row is one that was excluded or archived — not the shopper's to restore.
          The exception is a product whose combination space is past the eager-generation
          cap: those rows are deferred to first order by design.
        - **Never** values are not part of a variant at all.
        """
        line_by_attribute = {line.attribute.id: line for line in lines}
        for value in variant_values:
            line = line_by_attribute.get(value.attribute_id)
            if line is not None and line.create_variant == "Dynamic":
                return True
        combinations = 1
        for line in lines:
            if line.create_variant == "Always":
                combinations *= len(line.value_ids or [])
        return combinations > product.EAGER_VARIANT_LIMIT

    async def _resolve_configured_variant(self, product_id, value_ids, custom_values):
        """Resolve (or create) the variant for a configurable add-to-cart.

        Mirrors the backend configurator: partitions the chosen values by mode via the
        product's own resolver, then returns what the SHOPPER chose — the variant, the
        Never-mode options and the custom-text map. The line derives its description,
        surcharge and price from those itself, as every sale line does. Returns
        (data, error_message).

        Everything here arrives in a public request, so it is checked against what the
        shop actually offers before anything is created: the product must be one the
        catalogue lists, each value must be one of THIS product's attribute lines, one per
        line, and every line answered.
        """
        Product = get_model("Product")
        unavailable = t("This product is not available for purchase.")

        product = await Product.filter(id=product_id).first()
        if not product or not product.website_published or not product.sale_allowed:
            return None, unavailable

        if not isinstance(value_ids, list):
            return None, t("Please choose your options again.")
        chosen_ids = []
        for raw in value_ids:
            if isinstance(raw, bool) or not isinstance(raw, (int, str)):
                return None, t("Please choose your options again.")
            try:
                chosen_ids.append(int(raw))
            except ValueError:
                return None, t("Please choose your options again.")
        if len(set(chosen_ids)) != len(chosen_ids):
            return None, t("Please choose your options again.")

        # What this product offers: each value it lists, keyed to the line that lists it.
        config_lines = await product.get_configurable_attribute_lines()
        offered = {}
        for line in config_lines:
            for value in line.value_ids or []:
                offered[value.id] = (line, value)

        values = []
        answered_lines = set()
        for vid in chosen_ids:
            if vid not in offered:
                return None, t("That option is not available for this product.")
            line, value = offered[vid]
            if line.id in answered_lines:
                return None, t("Please choose one {attribute}.", attribute=line.attribute.name)
            answered_lines.add(line.id)
            values.append((line, value))

        # Every configurable attribute line must have a chosen value.
        for line in config_lines:
            if line.id not in answered_lines:
                return None, t("Please choose a {attribute}.", attribute=line.attribute.name)

        # Validate custom-value text where required.
        clean_custom = {}
        for line, v in values:
            if v.is_custom:
                text = (custom_values or {}).get(str(v.id)) or ""
                text = str(text).strip()
                if not text:
                    return None, t(
                        "Please enter a value for {attribute}.", attribute=line.attribute.name
                    )
                clean_custom[str(v.id)] = text

        value_records = [v for _line, v in values]
        try:
            match, variant_values, no_variant_values = await product.find_variant(value_records)
            if match is not None and match.active:
                # An existing row still has to be a combination the rules allow — the
                # resolver below checks that itself; this branch must not skip it.
                await product.check_combination(value_records)
                variant = match
            elif self._storefront_may_materialize(product, config_lines, variant_values):
                variant, variant_values, no_variant_values = await product.get_or_create_variant(
                    value_records
                )
            else:
                return None, t("This combination of options is not available.")
        except UserError as exc:
            return None, str(exc)

        refusal = await variant.storefront_refusal()
        if refusal:
            return None, refusal

        return (
            {
                "variant": variant,
                "no_variant_values": no_variant_values,
                "custom_values": clean_custom,
                "has_options": bool(no_variant_values or clean_custom),
            },
            None,
        )

    async def _add_variant_to_cart(self, cart, variant, quantity, config=None):
        """Put `quantity` of `variant` in `cart`, or say why not.

        The one path every storefront door adds through — the add-to-cart button, the
        configurator, move-from-wishlist — so publication, stock and pricing are judged the
        same way whichever door the shopper used. Returns None on success, or a
        `JSONResponse` carrying the refusal.
        """
        SaleOrderLine = get_model("SaleOrderLine")

        refusal = await variant.storefront_refusal()
        if refusal:
            return JSONResponse(content={"error": refusal}, status_code=409)

        # A configured line with options never merges (each configuration is
        # distinct); a plain variant add merges into its existing cart line.
        await cart.fetch_related("lines__product_variant")
        existing_line = None
        if not (config and config["has_options"]):
            for line in cart.lines or []:
                if line.product_variant and line.product_variant.id == variant.id:
                    existing_line = line
                    break

        desired_qty = (existing_line.quantity if existing_line else 0) + quantity
        availability_error = await variant.check_cart_availability(desired_qty)
        if availability_error:
            return JSONResponse(content={"error": availability_error}, status_code=409)

        if existing_line:
            await existing_line.update(quantity=desired_qty)
            return None

        # Only what the shopper chose. The line derives its description, its options'
        # surcharge and its price from the cart's own pricelist (`compute_description`,
        # `compute_option_price_extra`, `compute_unit_price`) — the same answer a quote typed
        # in the backend gets, rather than a second one written here.
        values = {"order": cart.id, "product_variant": variant.id, "quantity": quantity}
        if config:
            values["custom_values"] = config["custom_values"]
            values["no_variant_values"] = [["link", [v.id for v in config["no_variant_values"]]]]
        await SaleOrderLine.create(**values)
        return None

    async def _set_cart_line_quantity(self, line, raw_quantity):
        """Set a cart line to `raw_quantity`, or say why not — judged as an add is.

        Changing a quantity is buying more (or less) of the same thing, so it answers to the
        same rules as the add that created the line: publication, stock and a real number.
        It used to write the body's value straight onto the line, so a shopper could add
        one of a stock-limited product and update it to 10,000, keep a line whose product
        had been unpublished since, or crash the route with a non-numeric quantity.
        Zero or less still removes the line. Returns None on success, or the refusal.
        """
        if isinstance(raw_quantity, bool):
            raw_quantity = None
        try:
            number = float(raw_quantity)
        except (TypeError, ValueError):
            number = float("nan")
        if number != number or number in (float("inf"), float("-inf")):
            return JSONResponse(
                content={"error": t("Please enter a quantity greater than zero.")},
                status_code=400,
            )
        if number <= 0:
            await line.delete()
            return None
        quantity = self._positive_quantity(number)

        await line.fetch_related("product_variant")
        variant = line.product_variant
        if variant is not None:
            refusal = await variant.storefront_refusal()
            if refusal:
                return JSONResponse(content={"error": refusal}, status_code=409)
            availability_error = await variant.check_cart_availability(quantity)
            if availability_error:
                return JSONResponse(content={"error": availability_error}, status_code=409)
        await line.update(quantity=quantity)
        return None

    @route("/shop/api/cart/add", methods=["POST"], auth="public")
    async def cart_add(self, request: Request):
        """Add item to cart.

        Two shapes: a plain variant add (``variant_id``), or a configurable add
        (``product_id`` + ``value_ids`` [+ ``custom_values``]) which resolves/creates the
        variant on the fly and carries the Never-mode options + custom text on the line."""
        gate = await self._price_gate(request)
        if gate is not None:
            return gate

        body = await request.json()
        variant_id = body.get("variant_id")
        product_id = body.get("product_id")
        value_ids = body.get("value_ids")
        quantity = self._positive_quantity(body.get("quantity", 1))

        if not variant_id and not (product_id and value_ids):
            return JSONResponse(
                content={"error": "variant_id or (product_id + value_ids) is required"},
                status_code=400,
            )
        if quantity is None:
            return JSONResponse(
                content={"error": t("Please enter a quantity greater than zero.")},
                status_code=400,
            )

        with elevate():
            ProductVariant = get_model("ProductVariant")

            # The session id is settled BEFORE the cart is resolved and handed to it, so
            # a brand-new guest's first add creates a cart carrying the very cookie this
            # response is about to set. Minting it afterwards (as this did) left the cart
            # session-less: the next request found nothing and made a second one, while
            # the session-less cart was the one every other cookie-less visitor matched.
            session_id, new_session = self._ensure_session_id(request)

            # What is being bought is settled before a cart is opened for it, so a refused
            # add does not leave an empty quotation behind.
            config = None
            if product_id and value_ids:
                config, err = await self._resolve_configured_variant(
                    product_id, value_ids, body.get("custom_values")
                )
                if err:
                    return JSONResponse(content={"error": err}, status_code=400)
                variant = config["variant"]
            else:
                # `storefront_refusal` (in `_add_variant_to_cart`) is stock-agnostic;
                # quantity/stock enforcement is layered on by the ecommerce_inventory
                # bridge via check_cart_availability().
                variant = await ProductVariant.filter(id=variant_id).first()
                if not variant:
                    return JSONResponse(content={"error": "Product not found"}, status_code=404)
                refusal = await variant.storefront_refusal()
                if refusal:
                    return JSONResponse(content={"error": refusal}, status_code=409)

            cart, _ = await self._get_cart(request, create=True, session_id=session_id)

            refused = await self._add_variant_to_cart(cart, variant, quantity, config)
            if refused is not None:
                return refused

            # Update session on cart if new
            if new_session and not cart.ecommerce_session_id:
                await cart.update(ecommerce_session_id=new_session)

            # Reload cart
            await cart.fetch_related("lines", "lines__product_variant")
            data = await self._cart_to_json(cart, request=request)

            response = JSONResponse(content=data)
            if new_session:
                self._set_session_cookie(response, new_session)
            return response

    @route("/shop/api/cart/update", methods=["POST"], auth="public")
    async def cart_update(self, request: Request):
        """Update item quantity in cart."""
        gate = await self._price_gate(request)
        if gate is not None:
            return gate

        body = await request.json()
        line_id = body.get("line_id")
        quantity = body.get("quantity", 1)

        if not line_id:
            return JSONResponse(
                content={"error": "line_id is required"},
                status_code=400,
            )

        with elevate():
            SaleOrderLine = get_model("SaleOrderLine")

            # No cart at all is the same answer as no such line — and neither is a
            # reason to start one.
            cart, _ = await self._get_cart(request)
            line = (
                await SaleOrderLine.filter(id=line_id, order=cart.id).first()
                if cart is not None
                else None
            )
            if not line:
                return JSONResponse(
                    content={"error": "Cart item not found"},
                    status_code=404,
                )

            refused = await self._set_cart_line_quantity(line, quantity)
            if refused is not None:
                return refused

            await cart.fetch_related("lines", "lines__product_variant")
            return JSONResponse(content=await self._cart_to_json(cart, request=request))

    @route("/shop/api/cart/remove", methods=["POST"], auth="public")
    async def cart_remove(self, request: Request):
        """Remove item from cart."""
        gate = await self._price_gate(request)
        if gate is not None:
            return gate

        body = await request.json()
        line_id = body.get("line_id")

        if not line_id:
            return JSONResponse(
                content={"error": "line_id is required"},
                status_code=400,
            )

        with elevate():
            SaleOrderLine = get_model("SaleOrderLine")

            # No cart at all is the same answer as no such line — and neither is a
            # reason to start one.
            cart, _ = await self._get_cart(request)
            line = (
                await SaleOrderLine.filter(id=line_id, order=cart.id).first()
                if cart is not None
                else None
            )
            if not line:
                return JSONResponse(
                    content={"error": "Cart item not found"},
                    status_code=404,
                )

            await line.delete()

            await cart.fetch_related("lines", "lines__product_variant")
            return JSONResponse(content=await self._cart_to_json(cart, request=request))

    @route("/shop/api/cart/shipping-options", methods=["GET"], auth="public")
    async def cart_shipping_options(self, request: Request):
        """The shipping methods offered for this cart.

        Goes through the `ecom_shipping_options` hook, like the checkout page does, rather
        than reading the ShippingMethod catalog directly: shipping is an optional feature
        (inventory installs it from a settings toggle), so base ecommerce must not name a
        model that may not exist — it answered with a 500 on a store that had no shipping
        installed. The hook returns [] there. It also applies the country/company/weight
        eligibility the bridge enforces, which reading the catalog skipped: this endpoint
        was offering couriers the checkout page itself correctly hid.
        """
        gate = await self._price_gate(request)
        if gate is not None:
            return gate

        with elevate():
            cart, _ = await self._get_cart(request)
            # Nothing to deliver yet, so nothing to quote — and asking must not create.
            if cart is None:
                return JSONResponse(content={"methods": []})
            options = await cart.ecom_shipping_options()

            # `price` is what the method charges THIS cart, in the cart's currency — null when
            # it cannot be known until the method is applied (a live quote that failed).
            result = [
                {
                    "id": m.id,
                    "name": m.name,
                    "delivery_type": m.delivery_type,
                    "price": None if price is None else float(price),
                }
                for m, price in options
            ]

            return JSONResponse(content={"methods": result})

    @route("/shop/api/cart/shipping", methods=["POST"], auth="public")
    async def cart_set_shipping(self, request: Request):
        """Apply a shipping method to the cart and return the repriced cart.

        Choosing a delivery method changes what the order costs, so it is a change to the
        CART — not a preference the browser holds until checkout. Returning the whole cart
        means the totals a buyer reads are the ones the server just calculated.
        """
        gate = await self._price_gate(request)
        if gate is not None:
            return gate

        body = await request.json()
        method_id = body.get("method_id")

        with elevate():
            cart, _ = await self._get_cart(request)
            if cart is None:
                return JSONResponse(
                    content={"error": t("Your cart is empty.")},
                    status_code=400,
                )
            applied = await cart.ecom_apply_shipping(method_id) if method_id else None
            if method_id and applied is None:
                return JSONResponse(
                    content={"error": "That shipping method is not available."},
                    status_code=400,
                )

            cart = await get_model("SaleOrder").filter(id=cart.id).prefetch_related(
                "lines", "lines__product_variant"
            ).first()
            website = await self._get_website_for_request(request)
            currency_symbol = await self._get_currency_symbol(website)
            data = await self._cart_to_json(cart, currency_symbol=currency_symbol, request=request)
            return JSONResponse(content=data)

    @route("/shop/api/cart/count", methods=["GET"], auth="public")
    async def cart_count(self, request: Request):
        """Get cart item count for header badge."""
        # No 403 here: this only feeds the header badge, and a gated storefront simply has
        # no cart to count. Refusing would light up an error on every page.
        if await self._price_gate(request) is not None:
            return JSONResponse(content={"count": 0})

        with elevate():
            try:
                cart, _ = await self._get_cart(request)
                if cart is None:
                    return JSONResponse(content={"count": 0})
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
