# SPDX-License-Identifier: Apache-2.0
"""
EcommerceShopController - Extends WebController with shop/catalog routes.

Provides:
1. Product catalog listing with filtering, search, pagination
2. Product detail pages
3. Category-filtered listings
4. Product comparison page

Uses __inherit__ = "web" to get theme/navbar/footer from the website module.
"""

import os
from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import env_ctx, elevate, get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.template_compiler import currency_display_dict
from fullfinity.engine.utils import bounded_int, image_srcset, image_url
from fullfinity.engine.env import Env
from fullfinity.engine.jinja_filters import install_translation_global, template_bytecode_cache
from fullfinity.engine.module_registry import stamped_asset_url

from ._storefront import apply_website_company, prices_visible, sign_in_url
from ._pricing import (
    PRICELIST_COOKIE,
    card_price_range,
    pricing_options_props,
    repriced_cart_lines,
    request_pricing,
    resolve_storefront_pricing,
)


# Load ecommerce content templates
_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
shop_jinja_env = install_translation_global(
    Environment(
        loader=FileSystemLoader(_template_dir),
        bytecode_cache=template_bytecode_cache(),
        autoescape=True,
    )
)


def shop_installed_here() -> bool:
    """Whether the shop's own models exist on the database being served.

    A controller is composed into the `web` MRO from every LOADED module, not every
    INSTALLED one — so every hook on this class runs on databases where ecommerce was
    never installed, and anything it touches that ecommerce contributed is absent there.
    That includes the fields this module adds to `Website` by `__inherit__`
    (`shop_enabled`, the pricelist relations), which raise `AttributeError` rather than
    read as empty.

    `collect_content_sitemap_urls` has always guarded this way; the cost of missing it
    elsewhere was not symmetrical. On the sitemap a slip drops some URLs. On
    `_chrome_context` — which the website module calls for EVERY page, before the header —
    it took the whole site down and did it wearing three disguises: the homepage answered
    a redirect to the backend app, every CMS page answered 404, and /blog answered 500.
    Three bug reports, one cause, none of them naming the shop.
    """
    env = env_ctx.get()
    return "Product" in Env._model_caches.get(env.db_name, {})


class EcommerceShopController(Controller):
    """
    Composed into the shared `web` controller (``__inherit__``), so these routes render
    on the website's own chrome/theme pipeline and inherit its live-preview machinery.

    Routes:
    - GET /shop - Product catalog listing
    - GET /shop/category/<slug> - Category filtered listing
    - GET /shop/product/<slug> - Product detail page
    - GET /shop/search - Search results
    - GET /shop/compare - Product comparison
    """

    __inherit__ = "web"

    async def _build_render_context(self, page, layout_entries, request_context):
        context = await super()._build_render_context(page, layout_entries, request_context)
        # Not on a database without the shop: this hook runs for every page on every site
        # (see `shop_installed_here`), so an unguarded append puts a stylesheet belonging to
        # an uninstalled module in the <head> of a site that has no storefront.
        if not shop_installed_here():
            return context
        # Stamped: the storefront stylesheet is served at a stable url, so an unstamped
        # link leaves a browser rendering new shop markup against the previous CSS.
        context.setdefault("theme_css", []).append(
            stamped_asset_url("/ecommerce/static/src/css/ecommerce.css")
        )
        return context

    async def navbar_actions(self, render_context: dict) -> list:
        """The shop's controls in the site header: the cart, a wishlist, a currency picker.

        Descriptors, not markup — the header decides how they look, so the cart is drawn in each
        theme's own vocabulary instead of in Bootstrap's. See `WebController.navbar_actions`.

        Every entry carries a `url`, and the two islands are layered over their link rather than
        replacing it: the cart works before hydration and with no JavaScript, and a currency
        choice is written by the SERVER on that same request, so the open basket is re-priced
        instead of a cookie being set in one tab.

        Runs for EVERY web page, not just the shop's own routes: a shopper who switched to EUR
        and then read an About page would otherwise find the header offering to switch again from
        a state it had forgotten.
        """
        actions = await super().navbar_actions(render_context)
        if not shop_installed_here():
            return actions

        # Only when the merchant offers a real choice — a shop selling in one currency carries
        # no dead control.
        pricing = await self._pricing_props(render_context)
        if pricing:
            current = next(
                (o for o in pricing.get("options", []) if o.get("id") == pricing.get("currentId")),
                None,
            )
            actions.append({
                "key": "shop_pricelist",
                "label": "Select currency",
                "icon": "CircleDollarSign",
                "url": "/shop/pricelist",
                "text": (current or {}).get("currency") or (current or {}).get("name") or "",
                "component": "PricelistSelector",
                "props": pricing,
                "sequence": 10,
            })

        if render_context.get("is_authenticated"):
            actions.append({
                "key": "shop_wishlist",
                "label": "Wishlist",
                "icon": "Heart",
                "url": "/shop/wishlist",
                "sequence": 20,
            })

        actions.append({
            "key": "shop_cart",
            "label": "Shopping Cart",
            "icon": "ShoppingCart",
            "url": "/shop/cart",
            "component": "CartWidget",
            "sequence": 30,
        })

        actions.sort(key=lambda action: action.get("sequence", 100))
        return actions

    async def _pricing_props(self, request_context):
        """Picker props for the header, or None when there is nothing to choose between.

        This runs on the context builder for the WHOLE site, including pages that have
        nothing to do with the shop, so each way there is no picker to draw is answered
        explicitly: ecommerce not installed on this database at all, no request behind the
        render (a preview provider), no website, the shop switched off, or a storefront that
        offers a single pricelist.
        """
        # First, because on a database without ecommerce the `Website` fields read below do
        # not exist — and this hook runs before the header on every page of every site, so
        # raising here is indistinguishable from the site being broken.
        if not shop_installed_here():
            return None
        request = request_context.get("request")
        if request is None:
            return None
        website = await self._get_website_for_request(request)
        if website is None or not website.shop_enabled:
            return None
        pricing = await self._pricing(request, website)
        if not pricing.selectable:
            return None
        return pricing_options_props(pricing, next_path=request.url.path or "/shop")

    async def collect_content_sitemap_urls(self, website, base):
        """Contribute published shop-product URLs to the website sitemap."""
        urls = await super().collect_content_sitemap_urls(website, base)
        if not shop_installed_here():
            return urls
        Product = get_model("Product")
        # Published and not individually hidden from search — a product flagged
        # website_seo_noindex renders a noindex meta, so it must not appear in the sitemap.
        for product in await Product.filter(website_published__eq=True, website_seo_noindex__eq=False).all():
            if product.website_slug:
                urls.append((f"{base}/shop/product/{product.website_slug.strip('/')}", product.updated_date))
        return urls

    @route("/shop", methods=["GET"], auth="public")
    async def shop_catalog(self, request: Request):
        """Render product catalog listing page."""
        return await self._render_shop_catalog(request)

    @route("/shop/category/{category_slug}", methods=["GET"], auth="public")
    async def shop_category(self, request: Request, category_slug: str):
        """Render catalog filtered by category."""
        return await self._render_shop_catalog(request, category_slug=category_slug)

    @route("/shop/product/{product_slug}", methods=["GET"], auth="public")
    async def shop_product(self, request: Request, product_slug: str):
        """Render product detail page."""
        return await self._render_shop_product(request, product_slug)

    @route("/shop/product", methods=["GET"], auth="public")
    async def shop_product_preview(self, request: Request):
        """Preview the editable 'Product Page' template on a representative product.

        Used by the page builder's live preview (no specific product in the URL)."""
        return await self._render_shop_product(request, None)

    # Storefront pages are served by these routes and excluded from the website catch-all
    # (page_type != ""), so the page builder — which previews a page at `/<slug>` — would 404
    # on their sentinel slugs (`__shop__` / `__product__`). These aliases render the same
    # content at the sentinel slug so the builder's live preview works.
    @route("/__shop__", methods=["GET"], auth="public")
    async def shop_page_builder_preview(self, request: Request):
        """Render the Shop Page at its builder sentinel slug (same as `/shop`)."""
        return await self._render_shop_catalog(request)

    @route("/__product__", methods=["GET"], auth="public")
    async def product_page_builder_preview(self, request: Request):
        """Render the Product Page at its builder sentinel slug (a representative product)."""
        return await self._render_shop_product(request, None)

    @route("/shop/search", methods=["GET"], auth="public")
    async def shop_search(self, request: Request):
        """Render search results page."""
        return await self._render_shop_catalog(request)

    @route("/shop/compare", methods=["GET"], auth="public")
    async def shop_compare(self, request: Request):
        """Render product comparison page."""
        return await self._render_shop_compare(request)

    @route("/shop/api/featured", methods=["GET"], auth="public")
    async def shop_api_featured(self, request: Request):
        """Return featured products as JSON for section templates."""
        with elevate():
            env = env_ctx.get()
            Product = get_model("Product")

            limit = bounded_int(request.query_params.get("limit"), default=8, maximum=60)

            products = await (
                Product.filter(
                    website_published=True,
                    is_featured=True,
                    active=True,
                )
                .order_by("website_sequence ASC")
                .limit(limit)
                # Variants, because a pricelist rule is written against a variant — the card
                # price is the cheapest sellable one, exactly as in the grid.
                .prefetch_related("variants")
                .all()
            )

            # Same rule as every other surface: a storefront that hides prices from
            # anonymous visitors hides them here too, or the section block that renders
            # this JSON becomes the way around it.
            website = await self._get_website_for_request(request)
            show_prices = prices_visible(website, await self._is_signed_in())

            # Priced through the visitor's pricelist like every other surface — a block of
            # featured products showing list prices next to a grid showing pricelist ones
            # is the same disagreement, on the same page.
            if website is not None:
                await apply_website_company(website)
            pricing = await self._pricing(request, website)

            result = []
            for p in products:
                entry = {
                    "id": p.id,
                    "name": p.name,
                    "slug": p.website_slug or "",
                    # Card renditions, not the source photo — the island renders these at the
                    # same size as a grid card. `image_srcset` lets the browser pick by DPR.
                    "image": image_url(p.image, 512),
                    "image_srcset": image_srcset(p.image, 256, 512, 1024),
                    "short_description": p.website_short_description or "",
                    "avg_rating": p.avg_rating,
                    "review_count": p.review_count,
                    "show_price": show_prices,
                    "sign_in_url": sign_in_url("/shop"),
                }
                if show_prices:
                    # The pair, not just the figure — this block sits on the same page as the
                    # grid, and a featured card with no strikethrough beside a grid card with
                    # one says the two are differently priced when they are not.
                    card = await card_price_range(p, pricing)
                    entry["price"] = card["from"]
                    entry["list_price"] = card["list_from"]
                    entry["discounted"] = card["discounted"]
                result.append(entry)

            from fastapi.responses import JSONResponse

            return JSONResponse(content={"products": result})

    @route("/shop/api/categories", methods=["GET"], auth="public")
    async def shop_api_categories(self, request: Request):
        """Return published ecommerce categories as JSON for section templates."""
        with elevate():
            EcommerceCategory = get_model("EcommerceCategory")

            limit = bounded_int(request.query_params.get("limit"), default=100, maximum=200)
            featured_only = request.query_params.get("featured") == "true"

            # The requesting website's categories — the same set its sidebar lists — not
            # every website's: a grid block used to show another storefront's categories.
            website = await self._get_website_for_request(request)
            qs = EcommerceCategory.filter(active=True, published=True)
            if website:
                qs = qs.filter(EcommerceCategory.shown_on(website.id))
            if featured_only:
                qs = qs.filter(featured=True)

            categories = await qs.order_by("sequence ASC", "name ASC").limit(limit).all()

            result = []
            for c in categories:
                result.append(
                    {
                        "id": c.id,
                        "name": c.name,
                        "slug": c.slug or "",
                        "description": c.description or "",
                        "image": image_url(c.image, 512),
                        "image_srcset": image_srcset(c.image, 256, 512, 1024),
                        "icon": c.icon or "",
                    }
                )

            from fastapi.responses import JSONResponse

            return JSONResponse(content={"categories": result})

    # === Helpers ===

    async def _pricing(self, request, website):
        """This request's `StorefrontPricing`, for the visitor signed in on it."""
        with elevate():
            contact = await self._signed_in_contact()
            return await request_pricing(request, website, contact=contact)

    async def _indexed_pricelist(self, pricing, company_id):
        """The pricelist to run price SQL against, or None to fall back to `sale_price`.

        SQL needs a column, and a pricelist price only has one in `CatalogPrice`. That index
        is authoritative for ordering and bounds ONLY when it covers every product on the
        list — an incomplete index would not merely mis-sort the grid, it would drop the
        unindexed products out of it. `catalog_indexed` is the flag the builder sets when a
        list is fully covered.

        The company is checked separately and by query, because `catalog_indexed` is a
        property of the LIST while the rows are per company: a storefront selling as a
        company the builder has not seen yet (a website created since the last pass, or one
        whose shop was just switched on) would otherwise pass the flag check and then match
        no rows at all — an empty shop, which is far worse than a mis-scaled slider.
        """
        pricelist = pricing.pricelist if pricing is not None else None
        if pricelist is None:
            return None
        if not pricelist.catalog_indexed:
            return None
        CatalogPrice = get_model("CatalogPrice")
        if not await CatalogPrice.filter(pricelist=pricelist.id, company=company_id).exists():
            return None
        return pricelist

    async def _products_in_price_range(self, pricelist, company_id, min_price, max_price):
        """Product ids whose shown "from" price falls in the requested band.

        Keyed on `price_min` because that is the figure on the card: a range product reads
        "From £29", so a shopper sliding the maximum to £30 means "show me things I can
        start buying at £30", not "hide anything whose dearest variant exceeds it".
        """
        CatalogPrice = get_model("CatalogPrice")
        rows = CatalogPrice.filter(pricelist=pricelist.id, company=company_id)
        if min_price:
            rows = rows.filter(price_min__gte=float(min_price))
        if max_price:
            rows = rows.filter(price_min__lte=float(max_price))
        return await rows.values_list("product", flat=True).all()

    async def _price_ordered_page(
        self, query, pricelist, company_id, descending, limit, offset
    ):
        """One page of `query`, ordered by indexed price.

        Three steps because the ORM orders by fields on the model it is querying, and this
        price is one relation away: narrow to the filtered ids (a single column, so cheap
        even for a large catalogue), let the index do the ordering and pagination, then
        fetch that page and restore the order the ids came back in — `id__in` does not
        preserve it, and a grid that ignores the sort the shopper picked is not sorted.
        """
        Product = get_model("Product")
        CatalogPrice = get_model("CatalogPrice")

        candidate_ids = await query.values_list("id", flat=True).all()
        if not candidate_ids:
            return []

        ordered_ids = await (
            CatalogPrice.filter(
                pricelist=pricelist.id,
                company=company_id,
                product__id__in=list(candidate_ids),
            )
            .order_by(f"price_min {'DESC' if descending else 'ASC'}")
            .limit(limit)
            .offset(offset)
            .values_list("product", flat=True)
            .all()
        )
        if not ordered_ids:
            return []

        products = await Product.filter(id__in=list(ordered_ids)).prefetch_related("variants").all()
        by_id = {p.id: p for p in products}
        return [by_id[pid] for pid in ordered_ids if pid in by_id]

    async def _price_bounds(self, base_query, pricelist, company_id, is_internal_user, currency=None):
        """The slider's end points: cheapest and dearest product in the shop, as shown —
        in `currency`, the one the shop displays: products may be priced in different ones."""
        if pricelist is not None:
            CatalogPrice = get_model("CatalogPrice")
            rows = CatalogPrice.filter(pricelist=pricelist.id, company=company_id)
            if is_internal_user:
                rows = rows.filter(product__active=True)
            else:
                rows = rows.filter(
                    product__active=True,
                    product__website_published=True,
                    product__sale_allowed=True,
                )
            low = await rows.min("price_min") or 0
            high = await rows.max("price_max") or 0
            if high > low:
                return low, high
            # An index that has not produced a usable spread (an empty or single-priced
            # catalogue) is not a reason to draw a broken slider — fall through.

        low = await base_query.min("sale_price", in_currency=currency) or 0
        high = await base_query.max("sale_price", in_currency=currency) or 1000
        if low >= high:
            high = low + 100
        return low, high

    async def _card_price_ranges(self, products, pricing, company_id):
        """`{product id: {from, to, varies}}` for a page of cards.

        Reads the index where the row is demonstrably current and computes live where it is
        not, so a missed invalidation shows up as a mis-scaled slider rather than a wrong
        price on a card. The live answer is written back, so the page that noticed the
        staleness is also the one that repairs it.
        """
        CatalogPrice = get_model("CatalogPrice")
        pricelist = pricing.pricelist if pricing is not None else None

        rows = {}
        date_sensitive = False
        if pricelist is not None:
            rows = await CatalogPrice.rows_for(
                pricelist.id, company_id, [p.id for p in products]
            )
            date_sensitive = bool(pricelist.date_sensitive)

        display = {}
        for product in products:
            row = rows.get(product.id)
            if row is not None and await row.is_fresh(date_sensitive):
                display[product.id] = {
                    "from": row.price_min,
                    "to": row.price_max,
                    "varies": bool(row.varies),
                    "list_from": row.list_price_min,
                    "discounted": pricing.is_discounted(row.price_min, row.list_price_min),
                }
                continue

            display[product.id] = await self._card_price_range(product, pricing)
            if pricelist is not None:
                await CatalogPrice.refresh_for(pricelist, company_id, [product])
        return display

    async def _card_price_range(self, product, pricing):
        """The card's price, on the visitor's pricelist. See `card_price_range` — shared with
        the builder's preview provider so the two cannot disagree about what a card shows."""
        return await card_price_range(product, pricing)

    async def _get_currency_info(self, website, pricing=None):
        """(symbol, code) for the currency this visitor is shopping in."""
        currency = pricing.currency if pricing is not None else await get_shop_currency(website)
        if currency:
            return currency.symbol, currency.name or "USD"
        return "$", "USD"

    async def _get_currency_symbol(self, website, pricing=None):
        """Currency symbol for the currency this visitor is shopping in."""
        symbol, _ = await self._get_currency_info(website, pricing=pricing)
        return symbol

    async def _get_currency(self, website, pricing=None):
        """How the storefront renders an amount, as a plain dict: symbol, side, decimals and
        the grouping characters, straight off the Currency in force.

        A dict rather than the record because it serves both halves of the same page —
        `{{ x|money }}` for the server-rendered markup, and `{{ currency|tojson }}` in an
        island's data-props so the cart the customer edits in place formats identically to the
        cart the server drew.
        """
        currency = pricing.currency if pricing is not None else await get_shop_currency(website)
        return currency_display_dict(currency)

    @route("/shop/pricelist", methods=["GET"], auth="public")
    async def shop_set_pricelist(self, request: Request):
        """Switch the pricelist (and so the currency) this visitor shops in.

        A plain GET that sets a cookie and redirects, so the selector works as ordinary
        links with no JavaScript — and so the choice is written by the SERVER and actually
        sticks, rather than living only in whatever tab happened to set it.

        The open cart moves with the shopper. Leaving it behind would show a basket priced
        in the currency they just left, and let them check out on a pricelist the header
        says they are no longer on.
        """
        from fastapi.responses import RedirectResponse

        next_path = request.query_params.get("next") or "/shop"
        # Only same-site paths: `next` is visitor-supplied and reflected into a Location
        # header, which is an open redirect if it may name a host.
        if not next_path.startswith("/") or next_path.startswith("//"):
            next_path = "/shop"

        response = RedirectResponse(url=next_path, status_code=303)
        # Routes are registered from every loaded module, so this endpoint answers on a site
        # with no storefront too. Reading `shop_enabled` there raises rather than reading as
        # off — see `shop_installed_here`.
        if not shop_installed_here():
            return response
        website = await self._get_website_for_request(request)
        if website is None or not website.shop_enabled:
            return response

        requested = request.query_params.get("id")
        try:
            requested_id = int(requested) if requested else None
        except (TypeError, ValueError):
            requested_id = None
        if requested_id is None:
            return response

        with elevate():
            await apply_website_company(website)
            contact = await self._signed_in_contact()
            # Resolved with the requested id already in place, so validation is the same
            # code the render path uses: an id this visitor may not have simply does not
            # come back as the resolved pricelist, and the cookie is not written.
            request.cookies[PRICELIST_COOKIE] = str(requested_id)
            request.state.shop_pricing = None
            pricing = await resolve_storefront_pricing(request, website, contact=contact)
            if pricing.pricelist is None or pricing.pricelist.id != requested_id:
                return response

            response.set_cookie(
                PRICELIST_COOKIE,
                str(requested_id),
                max_age=60 * 60 * 24 * 365,
                samesite="lax",
                path="/",
            )

            # An EXISTING cart only. A visitor who switches currency before adding anything
            # has no basket to carry, and minting one here would leave an empty order behind
            # for every click of the control.
            SaleOrder = get_model("SaleOrder")
            cart = await SaleOrder.find_open_cart(request.cookies.get("cart_session"), contact)
            if cart is not None:
                await repriced_cart_lines(cart, pricing)

        return response

    # === Internal Rendering Methods ===

    async def _render_shop_catalog(self, request: Request, category_slug: str = None):
        """Render product catalog listing page."""
        self._current_request = request

        # Preview state (mode + the builder's draft theme/brand/chrome) must be loaded
        # BEFORE _build_render_context below, which is what consumes it.
        await self._load_preview_state(request)

        path = f"shop/category/{category_slug}" if category_slug else "shop"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            env = env_ctx.get()
            Product = get_model("Product")
            EcommerceCategory = get_model("EcommerceCategory")
            ProductAttributeValue = get_model("ProductAttributeValue")

            # Get website for theme/nav
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            # Company-scoped fields (sale_price) resolve against this storefront's company
            await apply_website_company(website)

            # The pricelist this visitor shops on. Every figure below goes through it, so
            # the grid shows the price the cart will charge rather than the list price.
            pricing = await self._pricing(request, website)

            # Check if current user is internal (can see unpublished products)
            group_names = env.user_data.get("group_names", [])
            is_internal_user = "core_internal" in group_names

            # May this visitor be shown prices at all? A storefront can require sign-in
            # for them, in which case the catalog still browses — names, images,
            # descriptions, ratings — but every figure is replaced by a sign-in link.
            show_prices = prices_visible(website, await self._is_signed_in())

            # Pagination
            page_num = bounded_int(request.query_params.get("page"), default=1)
            per_page = website.products_per_page or 12

            # Build product query — internal users see all products incl. unpublished
            if is_internal_user:
                query = Product.filter(active=True)
            else:
                query = Product.filter(
                    website_published=True,
                    active=True,
                    sale_allowed=True,
                )

            # Search
            search_term = request.query_params.get("search", "").strip()
            if search_term:
                # The MODEL owns what a search term means — its declared search set (name, SKU,
                # barcode, and the variants' codes) — so the storefront asks it rather than
                # writing its own. It used to match on name alone, which answered a shopper who
                # typed the code off the box with "no products found" for a product that was
                # right there. The same definition serves the backend list and every picker.
                query = query.filter(Product.search_q(search_term))

            # Category filter
            category = None
            if category_slug:
                category = await EcommerceCategory.filter(
                    EcommerceCategory.shown_on(website.id),
                    slug=category_slug,
                    published=True,
                ).first()
                if not category:
                    raise HTTPException(status_code=404, detail="Category not found")
                query = query.filter(ecommerce_categories__id__eq=category.id)

            # Price filter. Ignored outright when prices are withheld: filtering by a
            # price you may not see still ANSWERS the question — sweeping the range a few
            # times reads every price straight off the result counts.
            #
            # Filtered on the price this visitor is actually shown, which lives in the
            # catalogue index (`CatalogPrice`) because a pricelist price is computed, not
            # stored. `indexed_pricelist` is None when there is nothing to index against or
            # the index is not yet complete for this list, in which case everything below
            # falls back to the stored list price — a slider scaled to the wrong prices is
            # bad, a grid silently missing products because they have no index row is worse.
            min_price = request.query_params.get("min_price") if show_prices else None
            max_price = request.query_params.get("max_price") if show_prices else None
            index_company_id = website.company_id
            indexed_pricelist = await self._indexed_pricelist(pricing, index_company_id)

            if indexed_pricelist is not None:
                if min_price or max_price:
                    priced_ids = await self._products_in_price_range(
                        indexed_pricelist, index_company_id, min_price, max_price
                    )
                    query = query.filter(id__in=priced_ids or [0])
            else:
                if min_price:
                    query = query.filter(sale_price__gte=float(min_price))
                if max_price:
                    query = query.filter(sale_price__lte=float(max_price))

            # Attribute filters (attr_{id}={value_id},{value_id})
            active_attr_filters = {}
            for param_key, param_val in request.query_params.items():
                if param_key.startswith("attr_") and param_val:
                    try:
                        attr_id = int(param_key[5:])
                        value_ids = [int(v) for v in param_val.split(",") if v.strip()]
                        if value_ids:
                            active_attr_filters[attr_id] = value_ids
                    except (ValueError, TypeError):
                        continue

            # FACETS ARE COMPUTED HERE, and the position is the whole point.
            #
            # Before the attribute filters, so the sidebar offers what is REACHABLE rather
            # than only what is already chosen — computed after them, ticking "Bamboo" hides
            # Walnut and the shopper cannot switch or widen without clearing first.
            #
            # And before pagination, because `.limit()` MUTATES THE QUERYSET IN PLACE and
            # returns it: fetching page 1 leaves the limit on this very object, so a facet
            # pass that ran afterwards described one page instead of the result set. That was
            # invisible whenever the catalogue fitted on a page (12 of 12) and appeared the
            # moment it did not — an internal user seeing 21 products got the facets of the
            # first 12, i.e. two attribute groups instead of eight. Holding the RESULT rather
            # than the query is what makes this safe: another reference to `query` would be
            # mutated right along with it.
            facets = await self._compute_filter_facets(query)

            for attr_id, value_ids in active_attr_filters.items():
                query = query.filter(
                    attribute_lines__attribute__id__eq=attr_id,
                    attribute_lines__value_ids__id__in=value_ids,
                )

            # Rating filter
            min_rating = request.query_params.get("rating")
            if min_rating:
                try:
                    min_rating_val = int(min_rating)
                    if 1 <= min_rating_val <= 5:
                        query = query.filter(avg_rating__gte=min_rating_val)
                except (ValueError, TypeError):
                    min_rating = None

            # Sorting
            sort = request.query_params.get("sort", "sequence")
            sort_map = {
                "sequence": "website_sequence ASC",
                "price_asc": "sale_price ASC",
                "price_desc": "sale_price DESC",
                "newest": "created_date DESC",
                "name": "name ASC",
                "rating": "avg_rating DESC",
            }
            # Sorting by price leaks the ordering of prices we are withholding, so it is
            # refused rather than merely hidden from the dropdown.
            if not show_prices and sort in ("price_asc", "price_desc"):
                sort = "sequence"
            order = sort_map.get(sort, "website_sequence ASC")

            # Get total count
            total_products = await query.count()
            total_pages = max(1, (total_products + per_page - 1) // per_page)
            offset = (page_num - 1) * per_page

            if sort in ("price_asc", "price_desc") and indexed_pricelist is not None:
                # Ordering by the price the shopper is shown. `order_by` takes fields on the
                # model being queried and the price lives one relation away, so the page's
                # ids come from the index — ordered, paginated and intersected with the
                # filters in one statement — and the products are then fetched by id and put
                # back into that order.
                products = await self._price_ordered_page(
                    query,
                    indexed_pricelist,
                    index_company_id,
                    descending=(sort == "price_desc"),
                    limit=per_page,
                    offset=offset,
                )
            else:
                products = (
                    await query.order_by(order)
                    .limit(per_page)
                    .offset(offset)
                    .prefetch_related("variants")
                    .all()
                )

            # Per-product card price, on the visitor's own pricelist. Not computed at all
            # when prices are withheld — a figure that never reaches the page cannot leak
            # from it.
            product_price_display = {}
            if show_prices:
                product_price_display = await self._card_price_ranges(
                    products, pricing, index_company_id
                )

            # Which cards may be added to the basket without opening the product.
            #
            # Only a product offering the shopper NO choice qualifies: exactly one sellable
            # variant, and no configurable attribute lines. Anything else — a size, a colour, a
            # configurator — links through to the page instead, because adding "one of them" on
            # the shopper's behalf puts a variant nobody picked into the basket, and the cart
            # endpoint rightly refuses a bare product id for the same reason.
            quick_add_variants = {}
            if show_prices:
                for product in products:
                    sellable = [
                        v
                        for v in (product.variants or [])
                        if v.active and v.website_available is not False
                    ]
                    if len(sellable) != 1:
                        continue
                    if await product.get_configurable_attribute_lines():
                        continue
                    quick_add_variants[product.id] = sellable[0].id

            # Fetch categories for sidebar (with children)
            categories = await (
                EcommerceCategory.filter(
                    EcommerceCategory.shown_on(website.id),
                    published=True,
                    parent__isnull=True,
                )
                .order_by("sequence ASC")
                .prefetch_related("children")
                .all()
            )


            # Labels for the currently-active attribute filters, resolved directly from the
            # attribute values (NOT from `facets`). `facets` is computed over the result set,
            # so it goes empty when a filter combination matches nothing — and the removal
            # chips must stay visible precisely then, so a shopper can back a filter out of a
            # zero-result state instead of being stuck with only "Clear all".
            active_filter_labels = {}
            if active_attr_filters:
                all_active_value_ids = [vid for vids in active_attr_filters.values() for vid in vids]
                active_vals = (
                    await ProductAttributeValue.filter(id__in=all_active_value_ids)
                    .prefetch_related("attribute")
                    .all()
                )
                val_by_id = {v.id: v for v in active_vals}
                for attr_id, vids in active_attr_filters.items():
                    vals = [val_by_id[vid] for vid in vids if vid in val_by_id]
                    if not vals:
                        continue
                    active_filter_labels[attr_id] = {
                        "name": vals[0].attribute.translated("name") if vals[0].attribute else "",
                        "values": [{"id": v.id, "name": v.translated("name")} for v in vals],
                    }

            # Total count across all products (for "All Products" sidebar label)
            if is_internal_user:
                total_product_count = await Product.filter(active=True).count()
                price_base_query = Product.filter(active=True)
            else:
                total_product_count = await Product.filter(
                    website_published=True, active=True, sale_allowed=True
                ).count()
                price_base_query = Product.filter(website_published=True, active=True, sale_allowed=True)

            # Compute price range for slider. Withheld along with the prices themselves —
            # the slider's own end points are the cheapest and dearest product in the shop,
            # at the prices THIS shopper sees, so the handles land where their own figures
            # do rather than on a list-price scale they are never shown.
            price_min_val = 0
            price_max_val = 0
            if show_prices:
                price_min_val, price_max_val = await self._price_bounds(
                    price_base_query,
                    indexed_pricelist,
                    index_company_id,
                    is_internal_user,
                    currency=pricing.currency,
                )
                # Ensure min < max
                if price_min_val >= price_max_val:
                    price_max_val = price_min_val + 100

            # Build query string helper (preserves all active filters)
            base_url = f"/shop/category/{category_slug}" if category_slug else "/shop"

            def build_qs(**overrides):
                params = {}
                if search_term:
                    params["search"] = search_term
                if sort != "sequence":
                    params["sort"] = sort
                if min_price:
                    params["min_price"] = min_price
                if max_price:
                    params["max_price"] = max_price
                if min_rating:
                    params["rating"] = min_rating
                for a_id, v_ids in active_attr_filters.items():
                    params[f"attr_{a_id}"] = ",".join(str(v) for v in v_ids)
                # Apply overrides (empty string = remove)
                for k, v in overrides.items():
                    if v == "" or v is None:
                        params.pop(k, None)
                    else:
                        params[k] = str(v)
                qs = "&".join(f"{k}={v}" for k, v in params.items())
                return f"?{qs}" if qs else ""

            # Create mock page. The canonical is self-referencing on the clean listing
            # URL (keeping only ?page for deep pages) so the many filter/sort/search
            # permutations of a listing consolidate to one indexable URL instead of
            # spawning duplicate-content pages.
            page_title = category.translated("name") if category else "Shop"
            site_base = self._site_base_url(request, website)
            catalog_canonical = None
            if site_base:
                catalog_canonical = f"{site_base}{base_url}"
                if page_num > 1:
                    catalog_canonical += f"?page={page_num}"
            # Deliberately the SOURCE image, not a rendition: social cards want at least
            # 1200px on the long edge, above every size we derive. A downscaled og:image
            # is rejected or upscaled into mush by the scrapers, and it is fetched once by
            # a crawler rather than by every visitor, so the bytes do not matter here.
            if category and category.og_image:
                catalog_og_image = image_url(category.og_image)
            elif category and category.image:
                catalog_og_image = image_url(category.image)
            else:
                catalog_og_image = None
            mock_page = self._create_dynamic_page(
                website=website,
                name=page_title,
                meta_title=category.meta_title if category else None,
                meta_description=(
                    (category.meta_description or category.translated("description"))
                    if category
                    else "Browse our products"
                ),
                canonical_url=catalog_canonical,
                og_image=catalog_og_image,
                seo_noindex=bool(category.seo_noindex) if category else False,
            )

            currency_symbol = await self._get_currency_symbol(website, pricing=pricing)

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            render_context.update(
                {
                    "products": products,
                    "product_price_display": product_price_display,
                    "quick_add_variants": quick_add_variants,
                    "categories": categories,
                    "current_category": category,
                    "search_term": search_term,
                    "current_sort": sort,
                    "website": website,
                    "currency_symbol": currency_symbol,
                    "currency": await self._get_currency(website, pricing=pricing),
                    "base_url": base_url,
                    "build_qs": build_qs,
                    "facets": facets,
                    "active_attr_filters": active_attr_filters,
                    "active_filter_labels": active_filter_labels,
                    "min_rating": min_rating,
                    "is_internal_user": is_internal_user,
                    "total_product_count": total_product_count,
                    "show_prices": show_prices,
                    "sign_in_url": sign_in_url(f"{base_url}{build_qs()}"),
                    "price_range": {
                        "min": float(price_min_val),
                        "max": float(price_max_val),
                        "current_min": float(min_price) if min_price else None,
                        "current_max": float(max_price) if max_price else None,
                    },
                    "pagination": {
                        "page": page_num,
                        "total_pages": total_pages,
                        "total_products": total_products,
                        "has_prev": page_num > 1,
                        "has_next": page_num < total_pages,
                        "prev_url": f"{base_url}{build_qs(page=page_num - 1)}" if page_num > 1 else None,
                        "next_url": f"{base_url}{build_qs(page=page_num + 1)}" if page_num < total_pages else None,
                    },
                }
            )

            # The catalog body is the editable "Shop Page": its locked product-grid core
            # (which reads this render_context) plus any sections the merchant added around it.
            html_content = await self._render_template_page(
                request, "shop", website, mock_page, render_context
            )
            return await self._build_response(request, html_content, request_context)

    async def _compute_filter_facets(self, product_query):
        """Compute available attribute filter facets for the current product set."""
        return await compute_filter_facets(product_query)

    async def _render_shop_product(self, request: Request, product_slug: str):
        """Render product detail page."""
        self._current_request = request

        # Preview state (mode + the builder's draft theme/brand/chrome) must be loaded
        # BEFORE _build_render_context below, which is what consumes it.
        await self._load_preview_state(request)

        path = f"shop/product/{product_slug}" if product_slug else "shop/product"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            env = env_ctx.get()
            Product = get_model("Product")
            ProductReview = get_model("ProductReview")
            RecentlyViewedProduct = get_model("RecentlyViewedProduct")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            # Pin the render to this storefront's company, exactly as the catalogue does.
            # `sale_price` and `currency` are company_scoped, and an anonymous visitor carries
            # no selection — so without this the detail page resolves them against whichever
            # company answers first, and the same product can be priced one way in the grid and
            # another on its own page. Nothing raises; the number is simply the wrong company's.
            # elevate() does not cover this: it lifts permissions, not company isolation.
            await apply_website_company(website)

            # The pricelist this visitor shops on — the same answer the grid priced with,
            # and the one the cart will charge.
            pricing = await self._pricing(request, website)

            # Ecommerce managers can view unpublished products
            group_names = env.user_data.get("group_names", [])
            is_ecommerce_manager = "ecommerce_manager_group" in group_names

            # May this visitor be shown prices? The product page still renders in full —
            # gallery, description, attributes, reviews — with the price and the buy
            # controls replaced by a sign-in prompt.
            show_prices = prices_visible(website, await self._is_signed_in())

            _product_prefetch = (
                "variants",
                "variants__attribute_values",
                "variants__attribute_values__attribute",
                "ecommerce_categories",
                "additional_images",
            )

            if not product_slug:
                # Builder preview of the "Product Page" template — no specific product in the
                # URL, so render a representative one so the merchant can see the layout.
                sample_filter = dict(active=True)
                if not is_ecommerce_manager:
                    sample_filter["website_published"] = True
                product = (
                    await Product.filter(**sample_filter).prefetch_related(*_product_prefetch).first()
                )
                if not product:
                    return HTMLResponse(
                        "<div style='padding:3rem;text-align:center;font-family:sans-serif;color:#666'>"
                        "Add a published product to preview the Product page.</div>"
                    )
            else:
                # Find product by slug first, then fall back to ID
                slug_filter = dict(website_slug=product_slug, active=True)
                if not is_ecommerce_manager:
                    slug_filter["website_published"] = True

                product = (
                    await Product.filter(**slug_filter).prefetch_related(*_product_prefetch).first()
                )

            if not product and product_slug and product_slug.isdigit():
                id_filter = dict(id=int(product_slug), active=True)
                if not is_ecommerce_manager:
                    id_filter["website_published"] = True

                product = (
                    await Product.filter(
                        **id_filter,
                    )
                    .prefetch_related(
                        "variants",
                        "variants__attribute_values",
                        "variants__attribute_values__attribute",
                        "ecommerce_categories",
                        "additional_images",
                    )
                    .first()
                )

            if not product:
                raise HTTPException(status_code=404, detail="Product not found")

            # Fetch reviews
            reviews = (
                await ProductReview.filter(
                    product=product.id,
                    state="Published",
                )
                .order_by("created_date DESC")
                .limit(10)
                .all()
            )

            # Record recently viewed
            session_id = request.cookies.get("cart_session")

            # Reviews this visitor has already voted helpful — the button renders spent, so
            # they aren't invited to cast a vote the endpoint will decline to count.
            helpful_voted_ids = await get_model("ProductReviewVote").voted_review_ids(
                [r.id for r in reviews],
                contact=await self._signed_in_contact(),
                session_id=session_id,
            )

            await RecentlyViewedProduct.record_view(
                product_id=product.id,
                session_id=session_id,
                website=website,
            )

            # Fetch recently viewed (for "you may also like" section)
            recently_viewed = []
            if session_id:
                rv_records = (
                    await RecentlyViewedProduct.filter(
                        session_id=session_id,
                        website=website.id,
                    )
                    .order_by("viewed_at DESC")
                    .limit(6)
                    .prefetch_related("product")
                    .all()
                )
                recently_viewed = [rv.product for rv in rv_records if rv.product and rv.product.id != product.id][:4]

            # What to merchandise alongside this product — the merchant's curated cross-sell,
            # falling back to the same shop category. Fetched generously; the Related Products
            # section decides how many of them it shows.
            related_products = await product.related_products()

            # Merchandising strips are priced through the SAME resolver as the grid and the
            # product header. They used to render `product.sale_price` straight from the
            # record, which is the LIST price — so a visitor on a discounting pricelist saw
            # the reduced figure at the top of the page and the undiscounted one for the same
            # product in "You May Also Like" below it. One page, one product, two prices.
            #
            # Re-fetched with variants prefetched because the range is computed per variant:
            # `related_products()` and the recently-viewed records don't carry them, and an
            # unfetched relation reads as empty, which falls back to the product's own list
            # price and silently reintroduces exactly the bug this replaces.
            merchandised_ids = [
                p.id for p in list(recently_viewed) + list(related_products) if p
            ]
            merchandised_display = {}
            if merchandised_ids and show_prices:
                merchandised = (
                    await get_model("Product")
                    .filter(id__in=list(dict.fromkeys(merchandised_ids)))
                    .prefetch_related("variants")
                    .all()
                )
                merchandised_display = await self._card_price_ranges(
                    merchandised, pricing, website.company_id
                )

            # Self-referencing canonical + social image so the product page consolidates
            # its own URL and shares with a real card. og:image prefers the product's
            # dedicated social image, then its main image; the base template makes it
            # absolute. A merchant can keep a product out of search via website_seo_noindex.
            site_base = self._site_base_url(request, website)
            product_canonical = (
                f"{site_base}/shop/product/{product.website_slug.strip('/')}"
                if (site_base and product.website_slug)
                else None
            )
            if product.website_og_image:
                # Source image — see the catalog og:image note above.
                product_og_image = image_url(product.website_og_image)
            elif product.image:
                product_og_image = image_url(product.image)
            else:
                product_og_image = None

            mock_page = self._create_dynamic_page(
                website=website,
                name=product.translated("name"),
                meta_title=product.website_meta_title,
                meta_description=product.website_meta_description
                or product.translated("website_short_description")
                or "",
                canonical_url=product_canonical,
                og_image=product_og_image,
                seo_noindex=bool(product.website_seo_noindex),
            )

            currency_symbol, currency_code = await self._get_currency_info(website, pricing=pricing)

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            variants = product.variants or []

            variants_data = []
            for v in variants:
                if v.attribute_values:
                    name = ", ".join(av.name for av in (v.attribute_values or []))
                else:
                    name = v.name or ""

                # Stock display comes from the inventory bridge's get_shop_stock()
                # hook; base ecommerce returns None (stock-agnostic).
                qty_available = await v.get_shop_stock()

                # The EFFECTIVE policy: blank on a variant inherits the product's, so the
                # raw column would read an unset variant as a deliberate "no preorder".
                allow_preorder = await v._resolve_allow_preorder()

                available = v.website_available is not False
                if qty_available == 0 and not allow_preorder:
                    available = False

                payable, list_price = await pricing.priced(v)

                variants_data.append(
                    {
                        "id": v.id,
                        "name": name,
                        "price": payable,
                        # The undiscounted figure this variant's price came from. The island
                        # prices each variant client-side, so without it the header price
                        # loses its strikethrough the moment a shopper picks a variant —
                        # the discount would appear on page load and vanish on interaction.
                        # Equal to `price` when nothing discounted it; the island draws a
                        # strikethrough only when `listPrice > price`.
                        "listPrice": list_price,
                        "available": available,
                        "allowPreorder": allow_preorder,
                        "maxQty": qty_available,
                        # The attribute-value ids that define this variant — lets the island
                        # resolve a per-attribute selection back to its concrete variant.
                        "valueIds": [av.id for av in (v.attribute_values or [])],
                        # This variant's own image (if any) so the gallery can swap to it when
                        # the variant is selected. None → the gallery keeps the product image.
                        # The main-slot rendition, matching what the gallery loads for the
                        # product image — a swap must not download the source photo.
                        "image": image_url(v.image, 1024) or None,
                    }
                )

            # Configurable products (attribute lines with Always/Dynamic/Never modes,
            # custom values) drive a per-attribute selector in the AddToCart island instead
            # of a flat variant radio — the variant is resolved/created at add-to-cart.
            attributes_data = []
            for line in await product.get_configurable_attribute_lines():
                attributes_data.append(
                    {
                        "id": line.attribute.id,
                        "name": line.attribute.translated("name"),
                        "displayType": line.attribute.display_type or "Radio",
                        "values": [
                            {
                                "id": val.id,
                                "name": val.translated("name"),
                                "htmlColor": val.html_color or "",
                                "priceExtra": float(val.price_extra),
                                "isCustom": bool(val.is_custom),
                            }
                            for val in (line.value_ids or [])
                        ],
                    }
                )

            # Fallback: a product whose variants were created directly (an import, an API
            # call, or seed data) can have variants but no attribute lines. Derive the
            # per-attribute selectors from the variants' own attribute values so the
            # storefront still offers a modern per-attribute choice rather than degrading
            # to a flat whole-variant radio list. Prices ride on the variants themselves,
            # so the derived values carry no per-value surcharge — the island resolves the
            # chosen combination back to its variant (via valueIds) for pricing.
            if not attributes_data:
                attributes_data = self._attributes_from_variants(variants)

            # Configuration rules, so the storefront can stop OFFERING a combination the
            # server will refuse. Without them a shopper could pick a sport lid, type their
            # engraving text, press Add to Cart and only then be told the two cannot go
            # together — validation in the wrong place, at the worst moment.
            #
            # Only `Forbids` is sent. It is the half that can be judged from a partial
            # selection: once its condition is met, its targets can never become choosable
            # again. `Requires` says "you must ALSO pick one of these", which is not a reason
            # to grey anything out — an unfinished selection is not a wrong one — so it stays
            # server-side and is enforced when the line is added, along with reachability
            # (`completion_exists`). Sending it would mean shipping the solver to the client.
            #
            # `name` rides along because it is already written for a shopper; it becomes the
            # tooltip explaining why an option is unavailable. Sets are lists — the shape is
            # `load_for`'s, minus JSON's inability to carry a frozenset.
            Rule = get_model("ProductConfigurationRule")
            configuration_rules = [
                {
                    "name": rule["name"],
                    "when": sorted(rule["when"]),
                    "then": sorted(rule["then"]),
                }
                for rule in await Rule.load_for(product)
                if rule["type"] == "Forbids" and rule["then"]
            ]

            # Header price: like the grid card, a variant product whose variants span a range
            # shows "From <min>" rather than a flat base figure (the exact price is shown by the
            # configurator once a combination is picked). `price` in variants_data is already
            # base + variant extra.
            # The strikethrough beside "From <min>" is the cheapest variant's OWN undiscounted
            # price, so the pair is carried through as a pair rather than reduced to two
            # independent minima — see `_card_price_range` for why the alternative prints a
            # figure no variant ever cost.
            _sellable = [d for d in variants_data if d["available"]] or variants_data
            _base_price = float(product.sale_price)
            if _sellable:
                _cheapest = min(_sellable, key=lambda d: d["price"])
                _pmin = _cheapest["price"]
                _pmax = max(d["price"] for d in _sellable)
                _list_from = _cheapest["listPrice"]
            else:
                _pmin = _pmax = _list_from = _base_price
            price_display = (
                {
                    "from": _pmin,
                    "to": _pmax,
                    "varies": _pmax > _pmin,
                    "list_from": _list_from,
                    "discounted": pricing.is_discounted(_pmin, _list_from),
                }
                if show_prices
                else None
            )

            # The configurator's starting figure, before any attribute surcharge. Only the
            # island's FALLBACK path uses it — a chosen combination that resolves to a real
            # variant is priced from that variant, which already came through the pricelist.
            # It matters for a dynamically-created combination that has no variant row yet,
            # so it is priced the way the pricelist would price one: rules matched against a
            # variant of this product, deriving from the product's own list price rather
            # than that variant's. The per-value surcharges the island adds on top stay as
            # authored — the server re-prices the line at add-to-cart either way, so the
            # charge is never this number.
            base_price_display = 0.0
            if show_prices:
                if variants:
                    base_price_display = await pricing.price(
                        variants[0], list_price=float(product.sale_price)
                    )
                else:
                    base_price_display = float(product.sale_price)

            # The island prices each variant client-side, so withholding prices means
            # stripping them from the payload — not just hiding the element that draws
            # them. `available` stays: what is in stock is not a price.
            if not show_prices:
                # `listPrice` is stripped with `price`, not left behind. It is a real figure
                # for this variant, so shipping it while zeroing the other would hand the
                # withheld price to anyone who opened the page source — the undiscounted one,
                # which on an unreduced product is the price itself.
                variants_data = [{**d, "price": 0.0, "listPrice": 0.0} for d in variants_data]
                for attr in attributes_data:
                    for val in attr.get("values", []):
                        val["priceExtra"] = 0.0

            # Real availability for JSON-LD: in stock if any sellable variant is available
            # (or, for a stock-agnostic product with no variants, treated as available).
            product_in_stock = any(d["available"] for d in variants_data) if variants_data else True

            render_context.update(
                {
                    "product": product,
                    "variants": variants,
                    "price_display": price_display,
                    "product_in_stock": product_in_stock,
                    # Richer Open Graph type for product shares.
                    "og_type": "product",
                    "show_prices": show_prices,
                    "sign_in_url": sign_in_url(f"/shop/product/{product.website_slug or product.id}"),
                    "add_to_cart_props": {
                        "productId": product.id,
                        "currencySymbol": currency_symbol,
                        "variants": variants_data,
                        "attributes": attributes_data,
                        "configurationRules": configuration_rules,
                        "basePrice": base_price_display,
                        # The island draws a sign-in prompt in place of the price and the
                        # buy button. Withholding prices necessarily withholds buying: a
                        # buyer must not reach a total they were not allowed to see.
                        "showPrices": show_prices,
                        "signInUrl": sign_in_url(
                            f"/shop/product/{product.website_slug or product.id}"
                        ),
                    },
                    "reviews": reviews,
                    "helpful_voted_ids": helpful_voted_ids,
                    # Same key and same shape the grid uses, so a card renders identically
                    # wherever it appears.
                    "product_price_display": merchandised_display,
                    "recently_viewed": recently_viewed,
                    "related_products": related_products,
                    "website": website,
                    "currency_code": currency_code,
                    "currency_symbol": currency_symbol,
                    "currency": await self._get_currency(website, pricing=pricing),
                }
            )

            # Toolbar: Edit and SEO both open the page builder — the same door as any other
            # page, which is the point. Opened FOR THIS PRODUCT, the builder edits the shared
            # "Product Page" layout on the canvas while its settings panel binds to the
            # product, which is the record this page's name, URL and meta actually come from.
            # (_render_template_page only fills in an editUrl the route hasn't chosen.)
            if render_context.get("is_internal_user"):
                render_context["toolbar_data"] = {
                    **render_context.get("toolbar_data", {}),
                    "pageType": "product",
                    "pageId": product.id,
                    "editUrl": f"/app/website/page-builder/product/{product.id}",
                    "published": bool(product.website_published),
                    # The SEO light reports what this page actually PUTS IN ITS HEAD, not
                    # whether the two override fields happen to be filled in. A product
                    # with no custom meta still emits a real title ("Name | Site") and,
                    # where there is one, the short description — reading only the
                    # overrides showed a red "missing title and description" light on
                    # every product whose SEO the merchant had simply left on automatic.
                    "metaTitle": self._page_title(mock_page, render_context),
                    "metaDescription": mock_page.meta_description or "",
                }

            # The product body is the editable "Product Page": its locked product-detail core
            # (which reads this render_context) plus any sections the merchant added around
            # it — the shared ones from the template page, and this product's own, merged by
            # order. A band that belongs to one product (a size chart, an installation video)
            # is stored against the product, so it appears here and on no other product page.
            own_sections = (
                await get_model("WebPageLayout")
                .filter(product=product.id)
                .order_by("order ASC")
                .all()
            )
            html_content = await self._render_template_page(
                request, "product", website, mock_page, render_context, extra_entries=own_sections
            )
            return await self._build_response(request, html_content, request_context)

    def _attributes_from_variants(self, variants):
        """Group a product's variants' attribute values back into per-attribute selectors.

        Used when a variant product has no configured attribute lines: each variant still
        carries its own attribute values (Colour=Black, Wattage=15W), so we reconstruct the
        "Colour: Black/White", "Wattage: 15W/30W" choosers from them. Attributes and their
        values are ordered by their own `sequence`. Returns the same shape as the
        line-derived attributes (values carry priceExtra 0 — pricing comes from the resolved
        variant, not per-value surcharges). Requires each value's `attribute` to be
        prefetched (see `_product_prefetch`).
        """
        by_attr = {}  # attribute id -> {"attr": attribute, "values": {value id: value}}
        for v in variants:
            for av in v.attribute_values or []:
                attr = av.attribute
                if attr is None:
                    continue
                entry = by_attr.setdefault(attr.id, {"attr": attr, "values": {}})
                entry["values"].setdefault(av.id, av)

        attributes_data = []
        for entry in sorted(by_attr.values(), key=lambda e: (e["attr"].sequence, e["attr"].id)):
            attr = entry["attr"]
            values = sorted(entry["values"].values(), key=lambda x: (x.sequence, x.id))
            attributes_data.append(
                {
                    "id": attr.id,
                    "name": attr.translated("name"),
                    "displayType": attr.display_type or "Radio",
                    "values": [
                        {
                            "id": val.id,
                            "name": val.translated("name"),
                            "htmlColor": val.html_color or "",
                            "priceExtra": 0.0,
                            "isCustom": False,
                        }
                        for val in values
                    ],
                }
            )
        return attributes_data

    async def _render_shop_compare(self, request: Request):
        """Render product comparison page."""
        self._current_request = request
        await self._load_preview_state(request)

        path = "shop/compare"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            mock_page = self._create_dynamic_page(
                website=website,
                name="Compare Products",
                # Session-specific comparison of arbitrary products — never index it.
                seo_noindex=True,
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)
            render_context["website"] = website

            template = shop_jinja_env.get_template("shop_compare.jinja")
            compare_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [compare_content], render_context)
            return await self._build_response(request, html_content, request_context)


# =========================================================================
# Shop-grid data context — shared by the live /shop route and the page
# builder's section preview.
#
# The product grid is a DYNAMIC section: its content is the catalog, not its
# settings. So the section template declares `build_shop_grid_preview_context`
# as its `context_provider`; the builder's render_preview calls it and merges
# the result, letting the grid render in place with real data — the same
# preview path every static section uses (no full-page reload). The live route
# reuses the two helpers below so facet/currency logic isn't duplicated.
# =========================================================================


async def compute_filter_facets(product_query):
    """Available attribute filter facets for a product set (grouped attribute -> values)."""
    ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

    filtered_products = await product_query.skip_calculated_fields().all()
    product_ids = [p.id for p in filtered_products]
    if not product_ids:
        return {}

    attr_lines = await (
        ProductTemplateAttributeLine.filter(product__id__in=product_ids)
        .prefetch_related("attribute", "value_ids")
        .all()
    )

    facets = {}
    for line in attr_lines:
        attr = line.attribute
        if not attr or not attr.active:
            continue
        attr_id = attr.id
        if attr_id not in facets:
            facets[attr_id] = {
                "id": attr_id,
                "name": attr.translated("name"),
                "display_type": attr.display_type,
                "sequence": attr.sequence,
                "values": {},
            }
        for val in line.value_ids or []:
            vid = val.id
            if vid not in facets[attr_id]["values"]:
                facets[attr_id]["values"][vid] = {
                    "id": vid,
                    "name": val.translated("name"),
                    "html_color": val.html_color,
                    "count": 0,
                }
            facets[attr_id]["values"][vid]["count"] += 1

    result = {}
    for attr_id, data in facets.items():
        values = sorted(data["values"].values(), key=lambda v: v["name"])
        if len(values) >= 1:
            data["values"] = values
            result[attr_id] = data

    return dict(sorted(result.items(), key=lambda x: x[1]["sequence"]))


async def get_shop_currency(website):
    """The storefront's own fallback currency: `shop_currency`, else the database default.

    **Not the currency a shopper is looking at** — that follows the pricelist resolved for
    their request (`resolve_storefront_pricing`). This is the site-level fallback, for the
    case where nothing resolved a pricelist to take a currency from.

    Templates want the record, not just its symbol — grouping, decimals and symbol side all
    live on it, and a page that only received the symbol had to concatenate and round the
    amount itself. Put it in the render context as `currency` and `{{ x|money }}` resolves.
    """
    # A None website is answered, not crashed on: the empty-cart payload asks for the
    # site's fallback currency before anything has resolved a storefront.
    if website and website.shop_currency:
        await website.fetch_related("shop_currency")
        if website.shop_currency:
            return website.shop_currency
    Currency = get_model("Currency")
    return await Currency.filter().first()


async def get_currency_info(website):
    """(symbol, code) from the website's shop currency, else the DB default, else ($, USD)."""
    currency = await get_shop_currency(website)
    if currency:
        return currency.symbol, currency.name or "USD"
    return "$", "USD"


async def build_shop_grid_preview_context(website):
    """Build a representative Shop-grid render context for the page builder's live preview.

    Named as the ecommerce_shop_grid section template's ``context_provider``. Returns the same
    keys the /shop route feeds shop_grid.jinja, but for a default (unfiltered, first-page) view —
    enough for the builder to render and re-render the grid in place as its settings change.
    """
    Product = get_model("Product")
    EcommerceCategory = get_model("EcommerceCategory")
    env = env_ctx.get()

    # Company context so company-scoped sale_price resolves for the preview render.
    await apply_website_company(website)

    is_internal = "core_internal" in (env.user_data.get("group_names", []) or [])
    per_page = website.products_per_page or 12

    if is_internal:
        query = Product.filter(active=True)
    else:
        query = Product.filter(website_published=True, active=True, sale_allowed=True)

    total_products = await query.count()
    total_pages = max(1, (total_products + per_page - 1) // per_page)
    products = (
        await query.order_by("website_sequence ASC").limit(per_page).prefetch_related("variants").all()
    )

    # No request, so no shopper choice to honour: the preview shows the storefront's own
    # default pricelist, which is what a visitor arriving for the first time is priced on.
    pricing = await resolve_storefront_pricing(None, website)

    # The same computation the live grid performs. The preview used to carry its own copy of
    # this loop, which is how it came to render cards with no discount on them at all.
    product_price_display = {p.id: await card_price_range(p, pricing) for p in products}

    categories = await (
        EcommerceCategory.filter(EcommerceCategory.shown_on(website.id), published=True, parent__isnull=True)
        .order_by("sequence ASC")
        .prefetch_related("children")
        .all()
    )
    facets = await compute_filter_facets(query)
    symbol = pricing.currency.symbol if pricing.currency else "$"

    # Products may be priced in different currencies; the slider reads in the shop's.
    price_min_val = await query.min("sale_price", in_currency=pricing.currency) or 0
    price_max_val = await query.max("sale_price", in_currency=pricing.currency) or 1000
    if price_min_val >= price_max_val:
        price_max_val = price_min_val + 100

    return {
        "products": products,
        "product_price_display": product_price_display,
        "categories": categories,
        "current_category": None,
        "search_term": "",
        "current_sort": "sequence",
        "website": website,
        "currency_symbol": symbol,
        # The full display shape too, so `{{ x|money }}` renders in the preview exactly as
        # it does on the live grid instead of falling back to a bare symbol.
        "currency": currency_display_dict(pricing.currency),
        "base_url": "/shop",
        "build_qs": lambda **_kw: "",
        "facets": facets,
        "active_attr_filters": {},
        "active_filter_labels": {},
        "min_rating": None,
        "is_internal_user": is_internal,
        "total_product_count": total_products,
        "price_range": {"min": float(price_min_val), "max": float(price_max_val), "current_min": None, "current_max": None},
        "pagination": {
            "page": 1,
            "total_pages": total_pages,
            "total_products": total_products,
            "has_prev": False,
            "has_next": total_pages > 1,
            "prev_url": None,
            "next_url": None,
        },
    }


async def build_product_preview_context(website):
    """Build a representative Product-page render context for the page builder's live preview.

    Named as the ``context_provider`` of every section on the Product Page. A product page's
    sections are all dynamic — they render a product, its reviews, its neighbours — so with no
    context they preview as blank bands, and a merchant editing "Products Shown" would watch
    nothing happen.

    The page builder edits ONE layout that serves every product, so there is no particular
    product to show: this picks the first published one as a stand-in, exactly as the shop-grid
    provider shows the first page of the catalogue. Returns None when the catalogue is empty,
    which the caller reads as "render with the minimal context".
    """
    Product = get_model("Product")
    ProductReview = get_model("ProductReview")
    env = env_ctx.get()

    # Company context so company-scoped sale_price resolves for the preview render.
    await apply_website_company(website)

    product = (
        await Product.filter(website_published=True, active=True, sale_allowed=True)
        .order_by("website_sequence ASC", "id ASC")
        .prefetch_related("variants", "ecommerce_categories", "additional_images")
        .first()
    )
    if not product:
        return None

    # No request, so no shopper choice to honour — the storefront's default pricelist, the
    # same one the shop-grid preview shows.
    pricing = await resolve_storefront_pricing(None, website)
    symbol = pricing.currency.symbol if pricing.currency else "$"
    code = (pricing.currency.name if pricing.currency else "") or "USD"

    variants = [v for v in (product.variants or []) if v.active and v.website_available is not False]
    list_base = float(product.sale_price)
    if variants:
        base = await pricing.price(variants[0], list_price=list_base)
    else:
        base = list_base
    # The header pair, from the same function the live page and the grid use, so a merchant
    # arranging the page sees the discount a shopper will see rather than a bare figure.
    header_price = await card_price_range(product, pricing)

    reviews = (
        await ProductReview.filter(product=product.id, state="Published")
        .order_by("created_date DESC")
        .limit(10)
        .all()
    )

    product_url = f"/shop/product/{product.website_slug or product.id}"

    # The merchandising strip below the fold is priced too, and by the same function — the
    # preview is meant to show the page, and a strip rendering list prices beside a
    # discounted header is the exact disagreement this change removes from the live page.
    preview_related = await product.related_products()
    related_display = {}
    if preview_related:
        priced_related = (
            await get_model("Product")
            .filter(id__in=[p.id for p in preview_related])
            .prefetch_related("variants")
            .all()
        )
        related_display = {p.id: await card_price_range(p, pricing) for p in priced_related}

    return {
        "product": product,
        "variants": variants,
        "price_display": header_price,
        "product_in_stock": True,
        "show_prices": True,
        "sign_in_url": sign_in_url(product_url),
        "add_to_cart_props": {
            "productId": product.id,
            "currencySymbol": symbol,
            "variants": [],
            "attributes": [],
            "configurationRules": [],
            "basePrice": base,
            "showPrices": True,
            "signInUrl": sign_in_url(product_url),
        },
        "reviews": reviews,
        "helpful_voted_ids": [],
        # The preview has no visitor, so there is no browsing trail to show — a merchant
        # arranging the page sees the empty state, which is the honest one here.
        "recently_viewed": [],
        "related_products": preview_related,
        "product_price_display": related_display,
        "website": website,
        "currency_code": code,
        "currency_symbol": symbol,
        "currency": currency_display_dict(pricing.currency),
        "is_authenticated": False,
        "seo_base_url": "",
    }
