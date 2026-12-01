# SPDX-License-Identifier: Apache-2.0
"""The catalogue's prices, materialised per (pricelist, company, product).

A pricelist price is *procedural* — rules matched per variant, per quantity, per date — so
there is no column for SQL to sort, filter or aggregate over. That is why the shop's price
slider, its min/max filter and its price sort were still reading the stored `sale_price`
while every displayed figure came from the pricelist: a shopper on a discounting list saw a
slider scaled to list prices and an ordering that was not the ordering of the prices in
front of them.

This is the column. One row per (pricelist, company, product) carrying the same range the
card shows — cheapest and dearest sellable variant — so the grid can order by it, bound a
slider with it, and filter on it in one statement.

**It is an index, never the source of truth.** A row is used for DISPLAY only when it is
demonstrably current (`stale` clear, and recomputed today when the pricelist has
date-bounded rules); otherwise the price is computed live and the row repaired on the way
past. So a missed invalidation costs a mis-scaled slider until the next refresh, never a
wrong price on a card — the failure mode is bounded by construction rather than by our
having thought of every write path.

`company` is part of the key because `sale_price` is `company_scoped`: the same product on
the same pricelist is a different number for a storefront selling as a different company.
"""


from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import convert_currency


class CatalogPrice(Model):
    _verbose_name = "Catalogue Price"
    _order_by = ["price_min ASC", "id ASC"]

    pricelist = ManyToOne(
        "Pricelist",
        related_name="catalog_prices",
        required=True,
        on_delete="CASCADE",
        description="Pricelist",
    )
    product = ManyToOne(
        "Product",
        related_name="catalog_prices",
        required=True,
        on_delete="CASCADE",
        description="Product",
        searchable=True,
    )
    # NOT `default=get_user_company`: this is an index of a company-scoped value, so the
    # company is part of what is being indexed and is always passed in explicitly by the
    # builder. A website with no company of its own indexes under a blank one.
    company = ManyToOne(
        "Company",
        related_name="catalog_prices",
        on_delete="CASCADE",
        description="Company",
    )

    # In the pricelist's currency — the prices the index caches are the pricelist's.
    price_min = Monetary(default=0.0, index=True, description="Lowest Price", currency_field="pricelist__currency")
    price_max = Monetary(default=0.0, description="Highest Price", currency_field="pricelist__currency")
    varies = Boolean(default=False, description="Price Varies by Variant")
    # The undiscounted price of the SAME variant that produced price_min, so a card served
    # from this index can show the reduction it is a reduction FROM. Without it the cached
    # path could only ever render a bare figure, and a discounted catalogue looked identical
    # to an undiscounted one for every product whose row was fresh.
    list_price_min = Monetary(
        default=0.0, description="Lowest Price Before Discount", currency_field="pricelist__currency"
    )

    stale = Boolean(
        default=True,
        index=True,
        description="Needs Recomputing",
        hint="Set when something the price derives from changed. A stale row is never shown to a shopper.",
    )
    computed_on = Date(description="Computed On")

    # =========================================================================
    # READING
    # =========================================================================

    async def is_fresh(self, date_sensitive: bool) -> bool:
        """May this row be shown to a shopper?

        `date_sensitive` comes from the pricelist: a rule with a start or end date makes
        every price on that list an answer *for a particular day*, so a row computed
        yesterday is not evidence about today even though nothing was written.
        """
        if self.stale:
            return False
        if not self.computed_on:
            return False
        if date_sensitive and self.computed_on != await company_today(self.company_id):
            return False
        return True

    async def rows_for(cls, pricelist_id, company_id, product_ids):
        """`{product id: row}` for a page of products. One query, not one per card."""
        if not pricelist_id or not product_ids:
            return {}
        rows = await cls.filter(
            pricelist=pricelist_id,
            company=company_id,
            product__id__in=list(product_ids),
        ).all()
        return {row.product_id: row for row in rows}

    # =========================================================================
    # INVALIDATION
    # =========================================================================

    async def mark_stale(cls, pricelist_id=None, product_id=None, product_ids=None):
        """Flag rows for recomputation. Cheap: one UPDATE, no price arithmetic.

        Called from the write paths of everything a price derives from. Marking too much
        is harmless (the refresh recomputes it); marking too little costs a stale slider,
        never a wrong displayed price — the reader verifies freshness before trusting a row.
        """
        query = cls.filter()
        if pricelist_id:
            query = query.filter(pricelist=pricelist_id)
        if product_id:
            query = query.filter(product=product_id)
        if product_ids:
            ids = list(product_ids)
            if not ids:
                return
            query = query.filter(product__id__in=ids)
        await query.update(stale=True)

    # =========================================================================
    # BUILDING
    # =========================================================================

    async def _indexed_companies(cls):
        """The companies the storefront actually prices as: one per shop-enabled website.

        Indexing every company in the database would multiply the table by companies that
        never sell online. A website with no company contributes the blank key, which is
        what `apply_website_company` leaves the render pinned to.
        """
        Website = get_model("Website")
        websites = await Website.filter(shop_enabled=True).all()
        seen = []
        for website in websites:
            company_id = website.company_id
            if company_id not in seen:
                seen.append(company_id)
        return seen or [None]

    def serves(cls, pricelist, company_id) -> bool:
        """May this pricelist be indexed for this company at all?

        A pricelist that declares a company is that company's; a blank one is the group's.
        Indexing every list under every company would not merely waste rows — it would
        pair a storefront with prices belonging to a different legal entity, and the
        cross-company write validation refuses the row outright (which is how this was
        found: an unrelated test created a product under a second company).
        """
        return pricelist.company_id is None or pricelist.company_id == company_id

    async def _range_for(cls, pricelist, product, company_id):
        """`(low, high, list_at_low)` for one product on one pricelist: cheapest and dearest
        sellable variant, plus the undiscounted price of the cheapest one.

        The same computation the live path performs — deliberately one function, so the index
        cannot drift from what it indexes. `list_at_low` pairs with `low` (the cheapest
        variant's own pre-discount figure), never the minimum across list prices, for the
        reason spelled out on the route's `_card_price_range`.
        """
        await product.fetch_related("variants", "currency")
        await pricelist.fetch_related("currency")

        # The struck-through figure is stored in the PRICELIST's currency, converted through
        # the engine's rate seam when the product is priced in another one. Storing the raw
        # `sale_price` instead would have the cached path render a dollar amount behind a euro
        # sign — and disagree with the live path, which converts. Where no converter is
        # registered the conversion returns None and the row records "no discount" rather than
        # a wrong number. Same rule, same function, both paths.
        pairs = []
        for variant in product.variants or []:
            if not variant.active or variant.website_available is False:
                continue
            list_price = float(await variant.get_sale_price() or 0)
            # `required_rate=False` for the same reason the shop routes ask for it: this
            # index backs the catalogue's price filter and sort, and a currency with no rate
            # on file must not stop the whole index building. See Pricelist.convert_from.
            payable = float(
                await pricelist.get_product_price(
                    variant, 1.0, list_price=list_price, required_rate=False
                )
                or 0
            )
            if (
                pricelist.currency_id
                and product.currency_id
                and product.currency_id != pricelist.currency_id
            ):
                converted = await convert_currency(
                    list_price, product.currency_id, pricelist.currency_id, company_id
                )
                list_price = payable if converted is None else float(converted)
            pairs.append((payable, list_price))
        if pairs:
            cheapest = min(pairs, key=lambda pair: pair[0])
            return cheapest[0], max(payable for payable, _ in pairs), cheapest[1]
        # Nothing sellable to price against; pricelist rules are written against variants,
        # so the product's own list price is all there is — and is both figures.
        base = float(product.sale_price)
        return base, base, base

    async def refresh_for(cls, pricelist, company_id, products):
        """(Re)compute rows for these products on this pricelist, for this company.

        Returns the number of rows written. Runs inside the company's scope because
        `sale_price` is company-scoped — reading it under the wrong company indexes another
        entity's numbers, silently and plausibly.
        """
        if not products or not cls.serves(pricelist, company_id):
            return 0

        # A product that declares a company is that company's, and is not in another's
        # catalogue at all — the storefront's own reads would not return it either. Filtered
        # here rather than at each caller so every path through the builder obeys it.
        products = [
            product
            for product in products
            if product.company_id is None or product.company_id == company_id
        ]
        if not products:
            return 0

        today = await company_today(company_id)
        existing = await cls.rows_for(pricelist.id, company_id, [p.id for p in products])

        written = 0
        with as_company(company_id):
            for product in products:
                low, high, list_at_low = await cls._range_for(pricelist, product, company_id)
                vals = {
                    "price_min": low,
                    "price_max": high,
                    "list_price_min": list_at_low,
                    "varies": high > low,
                    "stale": False,
                    "computed_on": today,
                }
                row = existing.get(product.id)
                if row is not None:
                    await row.update(**vals)
                else:
                    await cls.create(
                        pricelist=pricelist.id,
                        product=product.id,
                        company=company_id,
                        **vals,
                    )
                written += 1
        return written

    async def refresh_product(cls, product):
        """Bring one product's rows up to date on every indexed pricelist, now.

        Product-side edits are narrow — one product across a handful of pricelists — so they
        are repaired synchronously rather than left for the job. That keeps the index
        complete (a new product has rows the moment it exists, so a price-sorted grid cannot
        silently omit it) and keeps the common edit instantly consistent.
        """
        Pricelist = get_model("Pricelist")
        pricelists = await Pricelist.filter(active=True).all()
        companies = await cls._indexed_companies()
        for pricelist in pricelists:
            for company_id in companies:
                if not cls.serves(pricelist, company_id):
                    continue
                await cls.refresh_for(pricelist, company_id, [product])

    async def rebuild_pricelist(cls, pricelist, batch_size: int = 200):
        """Recompute a whole pricelist's index, in batches."""
        Product = get_model("Product")
        companies = await cls._indexed_companies()
        offset = 0
        total = 0
        while True:
            products = (
                await Product.filter(active=True)
                .order_by("id ASC")
                .limit(batch_size)
                .offset(offset)
                .prefetch_related("variants")
                .all()
            )
            if not products:
                break
            for company_id in companies:
                if not cls.serves(pricelist, company_id):
                    continue
                total += await cls.refresh_for(pricelist, company_id, products)
            offset += batch_size
        await pricelist.update(catalog_indexed=True)
        return total

    async def refresh_stale(cls, max_rows: int = 2000):
        """Cron entry point: repair what the write paths flagged, build what is missing.

        Bounded per run so a large catalogue is worked through over several passes rather
        than holding a worker for minutes. Whatever is left is picked up next time; until
        then the affected products still display correct prices (computed live) and only
        their ordering within the grid lags.
        """
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        # 1. Pricelists with no index at all — a newly created one, or a fresh install.
        for pricelist in await Pricelist.filter(active=True, catalog_indexed=False).all():
            await cls.rebuild_pricelist(pricelist)

        # 2. Rows explicitly flagged, plus rows that expired at midnight because their
        #    pricelist prices depend on the date.
        rows = await cls.filter(stale=True).limit(max_rows).prefetch_related("pricelist", "product").all()
        remaining = max_rows - len(rows)
        # Midnight is each company's own: a row expires when ITS company's day moves on.
        for company_id in await cls._indexed_companies():
            if remaining <= 0:
                break
            expired = (
                await cls.filter(
                    stale=False,
                    pricelist__date_sensitive=True,
                    company=company_id,
                    computed_on__lt=await company_today(company_id),
                )
                .limit(remaining)
                .prefetch_related("pricelist", "product")
                .all()
            )
            rows = list(rows) + list(expired)
            remaining -= len(expired)

        # Grouped so each pricelist's rules are fetched once rather than per product.
        grouped = {}
        for row in rows:
            grouped.setdefault((row.pricelist_id, row.company_id), []).append(row.product)

        refreshed = 0
        for (pricelist_id, company_id), products in grouped.items():
            pricelist = await Pricelist.filter(id=pricelist_id).first()
            if pricelist is None or not cls.serves(pricelist, company_id):
                continue
            refreshed += await cls.refresh_for(pricelist, company_id, products)

        # 3. Products that have no row yet on an indexed pricelist (a product created before
        #    this module was installed, or while a rebuild was mid-flight). Without this a
        #    price-sorted grid would silently omit them, which is worse than a stale figure.
        for pricelist in await Pricelist.filter(active=True, catalog_indexed=True).all():
            for company_id in await cls._indexed_companies():
                if not cls.serves(pricelist, company_id):
                    continue
                indexed = await cls.filter(pricelist=pricelist.id, company=company_id).count()
                eligible = await Product.filter(active=True).count()
                if indexed < eligible:
                    await cls.rebuild_pricelist(pricelist)
                    break

        return refreshed
