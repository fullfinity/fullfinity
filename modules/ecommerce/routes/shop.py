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
from jinja2 import Environment, FileSystemLoader, FileSystemBytecodeCache

from fullfinity.engine.base import env_ctx, elevate, get_model
from fullfinity.engine.controller import Controller, route


# Load ecommerce content templates
_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
shop_jinja_env = Environment(
    loader=FileSystemLoader(_template_dir),
    bytecode_cache=FileSystemBytecodeCache(),
)


class EcommerceShopController(Controller):
    """
    Extends WebControllerWebsite with ecommerce shop routes.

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
        context.setdefault("theme_css", []).append("/ecommerce/static/src/css/ecommerce.css")
        return context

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

            limit = int(request.query_params.get("limit", 8))

            products = await (
                Product.filter(
                    website_published=True,
                    is_featured=True,
                    active=True,
                )
                .order_by("website_sequence ASC")
                .limit(limit)
                .all()
            )

            result = []
            for p in products:
                result.append(
                    {
                        "id": p.id,
                        "name": p.name,
                        "slug": p.website_slug or "",
                        "price": p.sale_price or 0,
                        "image": f"/filestore/view/{p.image}" if p.image else "",
                        "short_description": p.website_short_description or "",
                        "avg_rating": p.avg_rating or 0,
                        "review_count": p.review_count or 0,
                    }
                )

            from fastapi.responses import JSONResponse

            return JSONResponse(content={"products": result})

    @route("/shop/api/categories", methods=["GET"], auth="public")
    async def shop_api_categories(self, request: Request):
        """Return published ecommerce categories as JSON for section templates."""
        with elevate():
            EcommerceCategory = get_model("EcommerceCategory")

            limit = int(request.query_params.get("limit", 100))
            featured_only = request.query_params.get("featured") == "true"

            qs = EcommerceCategory.filter(active=True, published=True)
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
                        "image": f"/filestore/view/{c.image}" if c.image else "",
                        "icon": c.icon or "",
                    }
                )

            from fastapi.responses import JSONResponse

            return JSONResponse(content={"categories": result})

    # === Helpers ===

    async def _get_currency_info(self, website):
        """Get currency symbol and code from website pricelist/currency or default."""
        if website.shop_currency:
            await website.fetch_related("shop_currency")
            if website.shop_currency:
                return website.shop_currency.symbol, website.shop_currency.name or "USD"
        env = env_ctx.get()
        Currency = get_model("Currency")
        default = await Currency.filter().first()
        if default:
            return default.symbol, default.name or "USD"
        return "$", "USD"

    async def _get_currency_symbol(self, website):
        """Get currency symbol from website pricelist/currency or default."""
        symbol, _ = await self._get_currency_info(website)
        return symbol

    # === Internal Rendering Methods ===

    async def _render_shop_catalog(self, request: Request, category_slug: str = None):
        """Render product catalog listing page."""
        self._current_request = request

        preview = request.query_params.get("preview")
        self._preview_mode = bool(preview)

        path = f"shop/category/{category_slug}" if category_slug else "shop"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            env = env_ctx.get()
            Product = get_model("Product")
            EcommerceCategory = get_model("EcommerceCategory")

            # Get website for theme/nav
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            # Ensure company context is set from the website so company-scoped fields
            # (e.g. sale_price) resolve correctly for public/unauthenticated visitors
            if not env.active_company_ids:
                if website.company:
                    env.active_company_ids = [website.company.id]

            # Check if current user is internal (can see unpublished products)
            group_names = env.user_data.get("group_names", [])
            is_internal_user = "core_internal" in group_names

            # Pagination
            page_num = int(request.query_params.get("page", 1))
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
                query = query.filter(name__icontains=search_term)

            # Category filter
            category = None
            if category_slug:
                category = await EcommerceCategory.filter(
                    slug=category_slug,
                    published=True,
                    website=website.id,
                ).first()
                if not category:
                    raise HTTPException(status_code=404, detail="Category not found")
                query = query.filter(ecommerce_categories__id__eq=category.id)

            # Price filter
            min_price = request.query_params.get("min_price")
            max_price = request.query_params.get("max_price")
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
            order = sort_map.get(sort, "website_sequence ASC")

            # Get total count
            total_products = await query.count()
            total_pages = max(1, (total_products + per_page - 1) // per_page)

            # Fetch products
            products = await query.order_by(order).limit(per_page).offset((page_num - 1) * per_page).all()

            # Fetch categories for sidebar (with children)
            categories = await (
                EcommerceCategory.filter(
                    published=True,
                    website=website.id,
                    parent__isnull=True,
                )
                .order_by("sequence ASC")
                .prefetch_related("children")
                .all()
            )

            # Compute filter facets (available attributes/values)
            facets = await self._compute_filter_facets(query)

            # Total count across all products (for "All Products" sidebar label)
            if is_internal_user:
                total_product_count = await Product.filter(active=True).count()
                price_base_query = Product.filter(active=True)
            else:
                total_product_count = await Product.filter(
                    website_published=True, active=True, sale_allowed=True
                ).count()
                price_base_query = Product.filter(website_published=True, active=True, sale_allowed=True)

            # Compute price range for slider
            price_min_val = await price_base_query.min("sale_price") or 0
            price_max_val = await price_base_query.max("sale_price") or 1000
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

            # Create mock page
            page_title = category.name if category else "Shop"
            mock_page = self._create_mock_page(
                website=website,
                name=page_title,
                meta_title=f"{page_title} | {website.name}",
                meta_description=category.description if category else "Browse our products",
            )

            currency_symbol = await self._get_currency_symbol(website)

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            render_context.update(
                {
                    "products": products,
                    "categories": categories,
                    "current_category": category,
                    "search_term": search_term,
                    "current_sort": sort,
                    "website": website,
                    "currency_symbol": currency_symbol,
                    "base_url": base_url,
                    "build_qs": build_qs,
                    "facets": facets,
                    "active_attr_filters": active_attr_filters,
                    "min_rating": min_rating,
                    "is_internal_user": is_internal_user,
                    "total_product_count": total_product_count,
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

            template = shop_jinja_env.get_template("shop_catalog.jinja")
            shop_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [shop_content], render_context)
            return await self._build_response(request, html_content, request_context)

    async def _compute_filter_facets(self, product_query):
        """Compute available attribute filter facets for the current product set."""
        env = env_ctx.get()
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

        # Get IDs of products in the current filtered set (without pagination)
        filtered_products = await product_query.skip_calculated_fields().all()
        product_ids = [p.id for p in filtered_products]
        if not product_ids:
            return {}

        # Get attribute lines for these products
        attr_lines = await (
            ProductTemplateAttributeLine.filter(product__id__in=product_ids)
            .prefetch_related("attribute", "value_ids")
            .all()
        )

        # Group by attribute
        facets = {}
        for line in attr_lines:
            attr = line.attribute
            if not attr or not attr.active:
                continue
            attr_id = attr.id
            if attr_id not in facets:
                facets[attr_id] = {
                    "id": attr_id,
                    "name": attr.name,
                    "display_type": attr.display_type,
                    "sequence": attr.sequence,
                    "values": {},
                }
            for val in line.value_ids or []:
                vid = val.id
                if vid not in facets[attr_id]["values"]:
                    facets[attr_id]["values"][vid] = {
                        "id": vid,
                        "name": val.name,
                        "html_color": val.html_color,
                        "count": 0,
                    }
                facets[attr_id]["values"][vid]["count"] += 1

        # Convert values dict to sorted list, filter out attributes with <2 values
        result = {}
        for attr_id, data in facets.items():
            values = sorted(data["values"].values(), key=lambda v: v["name"])
            if len(values) >= 1:
                data["values"] = values
                result[attr_id] = data

        # Sort by sequence
        return dict(sorted(result.items(), key=lambda x: x[1]["sequence"]))

    async def _render_shop_product(self, request: Request, product_slug: str):
        """Render product detail page."""
        self._current_request = request

        preview = request.query_params.get("preview")
        self._preview_mode = bool(preview)

        path = f"shop/product/{product_slug}"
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

            # Ecommerce managers can view unpublished products
            group_names = env.user_data.get("group_names", [])
            is_ecommerce_manager = "ecommerce_manager_group" in group_names

            # Find product by slug first, then fall back to ID
            slug_filter = dict(website_slug=product_slug, active=True)
            if not is_ecommerce_manager:
                slug_filter["website_published"] = True

            product = (
                await Product.filter(
                    **slug_filter,
                )
                .prefetch_related(
                    "variants",
                    "variants__attribute_values",
                    "ecommerce_categories",
                    "additional_images",
                )
                .first()
            )

            if not product and product_slug.isdigit():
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

            mock_page = self._create_mock_page(
                website=website,
                name=product.name,
                meta_title=product.website_meta_title or f"{product.name} | {website.name}",
                meta_description=product.website_meta_description or product.website_short_description or "",
            )

            currency_symbol, currency_code = await self._get_currency_info(website)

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

                available = v.website_available is not False
                if qty_available == 0 and not v.allow_preorder:
                    available = False

                variants_data.append(
                    {
                        "id": v.id,
                        "name": name,
                        "price": float((product.sale_price or 0) + (v.extra_price or 0)),
                        "available": available,
                        "allowPreorder": bool(v.allow_preorder),
                        "maxQty": qty_available,
                    }
                )

            render_context.update(
                {
                    "product": product,
                    "variants": variants,
                    "add_to_cart_props": {
                        "productId": product.id,
                        "currencySymbol": currency_symbol,
                        "variants": variants_data,
                    },
                    "reviews": reviews,
                    "recently_viewed": recently_viewed,
                    "website": website,
                    "currency_code": currency_code,
                    "currency_symbol": currency_symbol,
                }
            )

            # Override toolbar data for product page
            if render_context.get("is_internal_user"):
                render_context["toolbar_data"] = {
                    **render_context.get("toolbar_data", {}),
                    "pageType": "product",
                    "pageId": product.id,
                    "published": bool(product.website_published),
                    "editUrl": None,
                    "metaTitle": product.website_meta_title or "",
                    "metaDescription": product.website_meta_description or "",
                }

            template = shop_jinja_env.get_template("shop_product.jinja")
            product_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [product_content], render_context)
            return await self._build_response(request, html_content, request_context)

    async def _render_shop_compare(self, request: Request):
        """Render product comparison page."""
        self._current_request = request

        path = "shop/compare"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            mock_page = self._create_mock_page(
                website=website,
                name="Compare Products",
                meta_title=f"Compare Products | {website.name}",
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)
            render_context["website"] = website

            template = shop_jinja_env.get_template("shop_compare.jinja")
            compare_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [compare_content], render_context)
            return await self._build_response(request, html_content, request_context)
