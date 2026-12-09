# SPDX-License-Identifier: Apache-2.0
"""
Wishlist API - REST endpoints for wishlist operations.

The wishlist works for guests AND logged-in shoppers. A guest wishlist is keyed on
the same 'cart_session' cookie the cart uses (owned by the shared 'Website Visitor'
placeholder contact); when the shopper logs in, it is folded into their account by
Wishlist.get_or_create / merge_guest_wishlist on the next request.
"""

import os
import uuid
from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import elevate, get_model, t
from fullfinity.engine.i18n import t_plural
from fullfinity.modules.portal.utils.sections import portal_section
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.jinja_filters import install_translation_global, template_bytecode_cache

from ._storefront import apply_website_company, prices_visible, sign_in_url
from ._pricing import request_pricing
from .shop import get_shop_currency


_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
wishlist_jinja_env = install_translation_global(
    Environment(
        loader=FileSystemLoader(_template_dir),
        bytecode_cache=template_bytecode_cache(),
        autoescape=True,
    )
)


class EcommerceWishlistController(Controller):
    """Wishlist API and page."""

    __inherit__ = "web"

    def _get_session_id(self, request: Request):
        """Read the shared guest session id (same cookie as the cart)."""
        return request.cookies.get("cart_session")

    def _set_session_cookie(self, response, session_id):
        """Set the guest session cookie on a response (matches cart_api settings)."""
        response.set_cookie(
            "cart_session",
            session_id,
            max_age=60 * 60 * 24 * 30,  # 30 days
            httponly=True,
            samesite="lax",
        )
        return response

    async def _resolve_shopper(self, request: Request, create_session: bool = False):
        """Resolve the current shopper's (contact, session_id, new_session).

        contact is the real Contact when signed in, else None (guest) — resolved via
        `_signed_in_contact()`, never `env.user.contact`, which returns the one shared
        guest contact to every anonymous visitor and so merged all their wishlists into
        one. session_id is the guest cookie; when create_session is True and none exists,
        a fresh id is minted (returned as new_session so the caller can set the cookie on
        its response)."""
        contact = await self._signed_in_contact()

        session_id = self._get_session_id(request)
        new_session = None
        if not session_id and create_session:
            session_id = new_session = str(uuid.uuid4())
        return contact, session_id, new_session

    async def _shown_wishlist_items(self, wishlist):
        """The items of `wishlist` the shop still sells — the only ones it may show.

        A product saved while it was listed and unpublished since is withheld, not rendered:
        the page shows name, image and price, which the catalogue no longer does.
        """
        shown = []
        for item in wishlist.items or []:
            variant = item.product_variant
            if variant is not None and not await variant.storefront_refusal():
                shown.append(item)
        return shown

    async def portal_sections(self, visitor: dict) -> list:
        """The shopper's wishlist as a section of their account — in the menu and on the portal
        home, beside their orders, whenever it holds something."""
        sections = await super().portal_sections(visitor)
        user = visitor["user"]
        await user.fetch_related("contact")
        if not user.contact_id:
            return sections
        with elevate():
            count = await get_model("WishlistItem").filter(
                wishlist__contact=user.contact_id).count()
        sections.append(portal_section(
            key="wishlist", group="documents", label=t("Wishlist"), icon="bi-heart",
            url="/shop/wishlist", count=count,
            count_label=t_plural("{count} saved item", "{count} saved items", count=count),
            sequence=18))
        return sections

    @route("/shop/wishlist", methods=["GET"], auth="public")
    async def wishlist_page(self, request: Request):
        """Render wishlist page (works for guests and logged-in shoppers)."""
        self._current_request = request

        path = "shop/wishlist"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            Wishlist = get_model("Wishlist")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            # Company-scoped fields (sale_price) resolve against this storefront's company
            await apply_website_company(website)

            contact, session_id, _ = await self._resolve_shopper(request)

            # Same pricelist the catalogue and the cart use — a saved item must not be
            # quoted at a price that changes the moment it is moved into the basket.
            pricing = await request_pricing(request, website, contact=contact)

            items = []
            if contact or session_id:
                wishlist = await Wishlist.get_or_create(
                    contact=contact, session_id=session_id, website=website
                )
                if wishlist:
                    await wishlist.fetch_related(
                        "items", "items__product_variant", "items__product_variant__product"
                    )
                    items = await self._shown_wishlist_items(wishlist)

            # The variant's effective price on this visitor's pricelist — base plus the
            # surcharges of its own attribute values, then the pricelist's rules — keyed by
            # item, the same figure the catalog card shows. `variant.sale_price` alone is
            # the PRODUCT's base price, so a wishlisted "XL / Red" priced as if it were the
            # plain one.
            item_prices = {
                item.id: await pricing.price(item.product_variant)
                for item in items
                if item.product_variant
            }

            mock_page = self._create_dynamic_page(
                website=website,
                name="Wishlist",
                # Per-session personal list — never index it.
                seo_noindex=True,
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            render_context.update(
                {
                    "wishlist_items": items,
                    "item_prices": item_prices,
                    "website": website,
                    # `|money` reads this: symbol, symbol side, decimals (from the currency's
                    # rounding step) and the grouping characters. Without it the cards printed
                    # a bare two-decimal number while the rest of the storefront priced in the
                    # shop's currency.
                    "currency": pricing.currency or await get_shop_currency(website),
                    # A saved list is not a way around the price switch — the cards here
                    # carry the same figures the catalog withholds.
                    "show_prices": prices_visible(website, contact is not None),
                    "sign_in_url": sign_in_url("/shop/wishlist"),
                }
            )

            template = wishlist_jinja_env.get_template("wishlist_page.jinja")
            wishlist_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [wishlist_content], render_context)
            return await self._build_response(request, html_content, request_context)

    @route("/shop/api/wishlist", methods=["GET"], auth="public")
    async def wishlist_get(self, request: Request):
        """Get wishlist items (guest or logged-in)."""
        with elevate():
            Wishlist = get_model("Wishlist")

            contact, session_id, _ = await self._resolve_shopper(request)
            if not contact and not session_id:
                return JSONResponse(content={"items": []})

            website = await self._get_website_for_request(request)
            wishlist = await Wishlist.get_or_create(
                contact=contact, session_id=session_id, website=website
            )

            if not wishlist:
                return JSONResponse(content={"items": []})

            await wishlist.fetch_related(
                        "items", "items__product_variant", "items__product_variant__product"
                    )

            items = []
            for item in await self._shown_wishlist_items(wishlist):
                variant = item.product_variant
                items.append(
                    {
                        "id": item.id,
                        "variant_id": variant.id,
                        "name": variant.name if variant else "",
                    }
                )

            return JSONResponse(content={"items": items})

    @route("/shop/api/wishlist/add", methods=["POST"], auth="public")
    async def wishlist_add(self, request: Request):
        """Add product to wishlist (guest or logged-in)."""
        body = await request.json()
        variant_id = body.get("variant_id")

        if not variant_id:
            return JSONResponse(content={"error": "variant_id is required"}, status_code=400)

        with elevate():
            Wishlist = get_model("Wishlist")
            WishlistItem = get_model("WishlistItem")

            contact, session_id, new_session = await self._resolve_shopper(
                request, create_session=True
            )

            # A wishlist shows the product's name, image and price, so only what the shop
            # would sell may be saved: an id the catalogue never lists (unpublished,
            # archived, not for sale) used to be accepted and then rendered, which listed
            # internal products to anyone walking ids.
            variant = await get_model("ProductVariant").filter(id=variant_id).first()
            if variant is None:
                return JSONResponse(content={"error": "Product not found"}, status_code=404)
            refusal = await variant.storefront_refusal()
            if refusal:
                return JSONResponse(content={"error": refusal}, status_code=409)

            website = await self._get_website_for_request(request)
            wishlist = await Wishlist.get_or_create(
                contact=contact, session_id=session_id, website=website
            )

            # Check if already in wishlist
            existing = await WishlistItem.filter(
                wishlist=wishlist.id,
                product_variant=variant.id,
            ).first()

            if not existing:
                await WishlistItem.create(
                    wishlist=wishlist.id,
                    product_variant=variant.id,
                )

            response = JSONResponse(content={"success": True})
            if new_session:
                self._set_session_cookie(response, new_session)
            return response

    @route("/shop/api/wishlist/remove", methods=["POST"], auth="public")
    async def wishlist_remove(self, request: Request):
        """Remove product from wishlist (guest or logged-in)."""
        body = await request.json()
        item_id = body.get("item_id")
        variant_id = body.get("variant_id")

        with elevate():
            Wishlist = get_model("Wishlist")
            WishlistItem = get_model("WishlistItem")

            contact, session_id, _ = await self._resolve_shopper(request)
            if not contact and not session_id:
                return JSONResponse(content={"success": True})

            website = await self._get_website_for_request(request)
            wishlist = await Wishlist.get_or_create(
                contact=contact, session_id=session_id, website=website
            )
            if not wishlist:
                return JSONResponse(content={"success": True})

            if item_id:
                item = await WishlistItem.filter(id=item_id, wishlist=wishlist.id).first()
            elif variant_id:
                item = await WishlistItem.filter(
                    wishlist=wishlist.id,
                    product_variant=variant_id,
                ).first()
            else:
                return JSONResponse(content={"error": "item_id or variant_id required"}, status_code=400)

            if item:
                await item.delete()

            return JSONResponse(content={"success": True})

    @route("/shop/api/wishlist/move-to-cart", methods=["POST"], auth="public")
    async def wishlist_move_to_cart(self, request: Request):
        """Move a wishlist item to the shopping cart (guest or logged-in).

        Two rules this route used to skip, both inherited from the cart now:

        - The item is looked up in the CALLER's wishlist, exactly as remove does. An
          unscoped id let any visitor delete another shopper's wishlist entries (and add
          that item to their own cart) by counting upwards.
        - The add goes through the cart's own `_add_variant_to_cart`, so a product the
          shop no longer lists, sells or has in stock is refused here as it is on the
          add-to-cart button — a wishlist is a list of things once seen, not a way back
          into the cart for what was unpublished since.
        """
        gate = await self._price_gate(request)
        if gate is not None:
            return gate

        body = await request.json()
        item_id = body.get("item_id")

        if not item_id:
            return JSONResponse(content={"error": "item_id is required"}, status_code=400)

        with elevate():
            Wishlist = get_model("Wishlist")
            WishlistItem = get_model("WishlistItem")
            SaleOrder = get_model("SaleOrder")

            contact, session_id, new_session = await self._resolve_shopper(
                request, create_session=True
            )
            not_found = JSONResponse(content={"error": "Item not found"}, status_code=404)
            # A brand-new session has no wishlist to move anything out of.
            if not contact and new_session:
                return not_found

            website = await self._get_website_for_request(request)
            wishlist = await Wishlist.get_or_create(
                contact=contact, session_id=session_id, website=website
            )
            if not wishlist:
                return not_found

            item = (
                await WishlistItem.filter(id=item_id, wishlist=wishlist.id)
                .prefetch_related("product_variant")
                .first()
            )
            if not item or not item.product_variant:
                return not_found
            variant = item.product_variant

            refusal = await variant.storefront_refusal()
            if refusal:
                return JSONResponse(content={"error": refusal}, status_code=409)

            cart = await SaleOrder.get_or_create_cart(
                session_id=session_id,
                contact=contact,
                website=website,
            )

            refused = await self._add_variant_to_cart(cart, variant, 1)
            if refused is not None:
                return refused

            # Tag a brand-new guest cart with the session so the header cart can find it.
            if new_session and not cart.ecommerce_session_id:
                await cart.update(ecommerce_session_id=new_session)

            # Remove from wishlist
            await item.delete()

            response = JSONResponse(content={"success": True})
            if new_session:
                self._set_session_cookie(response, new_session)
            return response
