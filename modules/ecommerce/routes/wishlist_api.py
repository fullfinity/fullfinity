"""
Wishlist API - REST endpoints for wishlist operations.
Requires user authentication.
"""

import os
from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse
from jinja2 import Environment, FileSystemLoader, FileSystemBytecodeCache

from fullfinity.engine.base import env_ctx, elevate, get_model
from fullfinity.engine.controller import Controller, route


_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
wishlist_jinja_env = Environment(
    loader=FileSystemLoader(_template_dir),
    bytecode_cache=FileSystemBytecodeCache(),
)


class EcommerceWishlistController(Controller):
    """Wishlist API and page."""

    __inherit__ = "web"

    @route("/shop/wishlist", methods=["GET"], auth="user")
    async def wishlist_page(self, request: Request):
        """Render wishlist page."""
        self._current_request = request

        path = "shop/wishlist"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            env = env_ctx.get()
            Wishlist = get_model("Wishlist")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            user = env.user
            if user:
                await user.fetch_related("contact")
            contact = user.contact if user else None

            wishlist = None
            items = []
            if contact:
                wishlist = await Wishlist.get_or_create(contact=contact, website=website)
                if wishlist:
                    await wishlist.fetch_related("items", "items__product_variant")
                    items = wishlist.items or []

            mock_page = self._create_mock_page(
                website=website,
                name="Wishlist",
                meta_title=f"Wishlist | {website.name}",
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            render_context.update(
                {
                    "wishlist_items": items,
                    "website": website,
                }
            )

            template = wishlist_jinja_env.get_template("wishlist_page.jinja")
            wishlist_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [wishlist_content], render_context)
            return await self._build_response(request, html_content, request_context)

    @route("/shop/api/wishlist", methods=["GET"], auth="user")
    async def wishlist_get(self, request: Request):
        """Get wishlist items."""
        with elevate():
            env = env_ctx.get()
            Wishlist = get_model("Wishlist")

            user = env.user
            if user:
                await user.fetch_related("contact")
            contact = user.contact if user else None
            if not contact:
                return JSONResponse(content={"items": []})

            website = await self._get_website_for_request(request)
            wishlist = await Wishlist.get_or_create(contact=contact, website=website)

            if not wishlist:
                return JSONResponse(content={"items": []})

            await wishlist.fetch_related("items", "items__product_variant")

            items = []
            for item in wishlist.items or []:
                variant = item.product_variant
                items.append(
                    {
                        "id": item.id,
                        "variant_id": variant.id,
                        "name": variant.name if variant else "",
                    }
                )

            return JSONResponse(content={"items": items})

    @route("/shop/api/wishlist/add", methods=["POST"], auth="user")
    async def wishlist_add(self, request: Request):
        """Add product to wishlist."""
        body = await request.json()
        variant_id = body.get("variant_id")

        if not variant_id:
            return JSONResponse(content={"error": "variant_id is required"}, status_code=400)

        with elevate():
            env = env_ctx.get()
            Wishlist = get_model("Wishlist")
            WishlistItem = get_model("WishlistItem")

            user = env.user
            if user:
                await user.fetch_related("contact")
            contact = user.contact if user else None
            if not contact:
                return JSONResponse(content={"error": "Login required"}, status_code=401)

            website = await self._get_website_for_request(request)
            wishlist = await Wishlist.get_or_create(contact=contact, website=website)

            # Check if already in wishlist
            existing = await WishlistItem.filter(
                wishlist=wishlist.id,
                product_variant=variant_id,
            ).first()

            if not existing:
                await WishlistItem.create(
                    wishlist=wishlist.id,
                    product_variant=variant_id,
                )

            return JSONResponse(content={"success": True})

    @route("/shop/api/wishlist/remove", methods=["POST"], auth="user")
    async def wishlist_remove(self, request: Request):
        """Remove product from wishlist."""
        body = await request.json()
        item_id = body.get("item_id")
        variant_id = body.get("variant_id")

        with elevate():
            env = env_ctx.get()
            Wishlist = get_model("Wishlist")
            WishlistItem = get_model("WishlistItem")

            user = env.user
            if user:
                await user.fetch_related("contact")
            contact = user.contact if user else None
            if not contact:
                return JSONResponse(content={"error": "Login required"}, status_code=401)

            website = await self._get_website_for_request(request)
            wishlist = await Wishlist.get_or_create(contact=contact, website=website)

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

    @route("/shop/api/wishlist/move-to-cart", methods=["POST"], auth="user")
    async def wishlist_move_to_cart(self, request: Request):
        """Move a wishlist item to the shopping cart."""
        body = await request.json()
        item_id = body.get("item_id")

        if not item_id:
            return JSONResponse(content={"error": "item_id is required"}, status_code=400)

        with elevate():
            env = env_ctx.get()
            WishlistItem = get_model("WishlistItem")
            SaleOrder = get_model("SaleOrder")
            SaleOrderLine = get_model("SaleOrderLine")
            ProductVariant = get_model("ProductVariant")

            user = env.user
            if user:
                await user.fetch_related("contact")
            contact = user.contact if user else None
            if not contact:
                return JSONResponse(content={"error": "Login required"}, status_code=401)

            item = await WishlistItem.filter(id=item_id).first()
            if not item:
                return JSONResponse(content={"error": "Item not found"}, status_code=404)

            variant_id = item.product_variant.id

            # Get variant for price
            variant = await ProductVariant.filter(id=variant_id).first()
            if not variant:
                return JSONResponse(content={"error": "Product not found"}, status_code=404)

            website = await self._get_website_for_request(request)
            cart = await SaleOrder.get_or_create_cart(
                contact=contact,
                website=website,
            )

            # Add to cart
            description = variant.sale_description or variant.name
            await SaleOrderLine.create(
                order=cart.id,
                product_variant=variant_id,
                description=description,
                quantity=1,
                unit_price=variant.get_sale_price(),
            )

            # Remove from wishlist
            await item.delete()

            return JSONResponse(content={"success": True})
