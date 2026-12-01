# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.modules.website._seo import automatic_page_title

from ._helpers import slugify


class ProductEcommerceImage(Model):
    """Additional product images for the website."""

    _verbose_name = "Product Ecommerce Image"
    _name_field = "alt_text"
    _order_by = ["sequence ASC"]

    product = ManyToOne(
        "Product",
        related_name="ecommerce_image_links",
        required=True,
        on_delete="CASCADE",
    )
    image = File(
        description="Image",
        required=True,
        public=True,
    )
    alt_text = Char(
        max_length=255,
        description="Alt Text",
        translate=True,
    )
    sequence = Integer(
        default=10,
        description="Display Order",
    )


class ProductEcommerce(Model):
    """Extends Product with ecommerce/website-specific fields."""

    __inherit__ = "Product"

    # Publishing
    website_published = Boolean(
        default=False,
        description="Published on Website",
        hint="Make this product visible in the online shop",
    )
    website_sequence = Integer(
        default=10,
        description="Website Display Order",
    )

    # Website content
    website_description = Text(
        description="Website Description",
        hint="Rich description shown on the product page (supports HTML)",
        translate=True,
    )
    website_short_description = Char(
        max_length=500,
        description="Short Description",
        hint="Brief summary shown in product listings",
        translate=True,
    )
    website_slug = Char(
        max_length=255,
        description="URL Slug",
        hint="URL-friendly product name, e.g., 'blue-widget'",
    )

    # Additional images
    additional_images = OneToMany(
        "ProductEcommerceImage",
        related_name="product",
        description="Additional Images",
        clone=True,
    )

    # Flags
    is_featured = Boolean(
        default=False,
        description="Featured Product",
        hint="Show in featured product sections",
    )
    is_new = Boolean(
        default=False,
        description="New Arrival",
    )
    is_bestseller = Boolean(
        default=False,
        description="Bestseller",
    )
    # The store's preorder policy for this product, and the level most shops set it at.
    # Variants override it when only some of them are worth backordering; blank on a
    # variant inherits this. Without a level here it had to be repeated on every variant,
    # and turning preorder on for a product meant opening each one.
    allow_preorder = Boolean(
        default=False,
        description="Allow Pre-order",
        hint="Let customers add this to the cart even when it is out of stock.",
    )

    # Website SEO
    website_meta_title = Char(
        max_length=255,
        description="Meta Title",
        hint="Title in browser tabs, search results and social shares; the site name is added after it. "
             "Falls back to the product name when empty.",
        translate=True,
    )
    website_meta_description = Text(
        description="Meta Description",
        hint="Search-result and social-share description. Falls back to the short description.",
        translate=True,
    )
    website_meta_keywords = Char(
        max_length=255,
        description="Meta Keywords",
        hint="Comma-separated keywords (legacy; minor SEO value).",
    )
    website_og_image = File(
        description="Social Share Image",
        public=True,
        hint="Image shown when this product is shared on social media. Falls back to the product image.",
    )
    website_seo_noindex = Boolean(
        default=False,
        description="Hide from Search Engines",
        hint="Keep this product page out of search results (e.g. clearance or exclusive items). It stays reachable by direct link.",
    )

    # Ecommerce categories
    ecommerce_categories = ManyToMany(
        "EcommerceCategory",
        through="FkEcommerceCategoryProduct",
        related_name="products",
        description="Shop Categories",
    )

    # Review stats (computed)
    avg_rating = Float(
        description="Average Rating",
        aggregate=Avg("reviews__rating", filter=Q(state="Published")),
        store=True,
    )
    review_count = Integer(
        description="Review Count",
        aggregate=Count("reviews", filter=Q(state="Published")),
        store=True,
    )

    # What a materialised catalogue price derives from, on this model. A change to any of
    # these moves the number the shop grid sorts and filters by.
    _CATALOG_PRICE_FIELDS = frozenset({"sale_price", "active"})

    async def create(cls, records):
        for record in records:
            if record.get("name") and not record.get("website_slug"):
                record["website_slug"] = await cls._unique_slug(slugify(record["name"]))
        result = await super().create(records)

        # Index the new product immediately rather than waiting for the refresh job. This
        # is narrow work (one product across a few pricelists) and it keeps the index
        # COMPLETE — a price-sorted grid is driven off the index, so a product with no row
        # would not merely be mispriced, it would be missing from the listing entirely.
        CatalogPrice = get_model("CatalogPrice")
        for product in result:
            await CatalogPrice.refresh_product(product)
        return result

    async def update(cls, records, **vals):
        if "name" in vals and "website_slug" not in vals:
            for record in records:
                if not record.website_slug:
                    vals["website_slug"] = await cls._unique_slug(slugify(vals["name"]))
        result = await super().update(records, **vals)

        if cls._CATALOG_PRICE_FIELDS & set(vals):
            CatalogPrice = get_model("CatalogPrice")
            for record in records:
                await CatalogPrice.refresh_product(record)
        return result

    async def backfill_website_slugs(cls):
        """Give every product with no URL slug one, derived from its name.

        The slug is generated in `create` — but a catalog that already existed when this
        module was installed never ran that hook, and nothing else ever fills it in. An
        empty slug is not cosmetic: the shop grid links to a bare `/shop/product/`, the
        sitemap skips the product entirely, and its page emits no canonical URL. Runs on
        install and on every update of this module, and is idempotent (it only ever looks
        at products that have no slug), so repeating it costs one query.

        Returns the number of products given a slug.
        """
        missing = await cls.filter(
            Q(website_slug__isnull=True) | Q(website_slug="")
        ).all()
        for product in missing:
            if not product.name:
                continue
            await product.update(
                website_slug=await cls._unique_slug(slugify(product.name))
            )
        return len(missing)

    async def related_products(self, limit: int = 12):
        """Products to merchandise alongside this one, best answer first.

        Two sources, in order, because either one alone fails half the catalogue:

        - **Curated.** ``optional_products`` is the cross-sell a merchant already maintains
          for quoting, so a storefront that ignored it would ask them to curate the same
          relationships twice. It is a variant relation (a quote line buys a variant), so
          the variants are folded back to their products here.
        - **Same shop category.** What a curated-nothing catalogue still has to say. Without
          it the section would be empty on every product until someone did the work, which is
          how a good section gets deleted.

        Only published, sellable products, never this one, and never a duplicate. Returns at
        most ``limit``; the section decides how many of those it shows.
        """
        Product = get_model("Product")

        await self.fetch_related("optional_products", "ecommerce_categories")

        seen = {self.id}
        related = []

        for variant in self.optional_products or []:
            product_id = variant.product_id
            if not product_id or product_id in seen:
                continue
            seen.add(product_id)
            related.append(product_id)

        curated = []
        if related:
            found = await Product.filter(
                id__in=related, website_published=True, active=True, sale_allowed=True
            ).all()
            # Preserve the merchant's ordering — the catalogue query returns by id.
            by_id = {product.id: product for product in found}
            curated = [by_id[pid] for pid in related if pid in by_id]

        if len(curated) >= limit:
            return curated[:limit]

        category_ids = [category.id for category in (self.ecommerce_categories or [])]
        if not category_ids:
            return curated

        siblings = (
            await Product.filter(
                Q(ecommerce_categories__id__in=category_ids),
                website_published=True,
                active=True,
                sale_allowed=True,
            )
            .exclude(id__in=list(seen))
            .order_by("website_sequence ASC", "id ASC")
            .limit(limit - len(curated))
            .all()
        )

        return curated + list(siblings)

    # === Page builder contract (see WebsiteBuilderContentType) ===

    async def _og_image_ref(self):
        """The social-share image as the `{id, url}` reference a File field speaks.

        Not a URL string: a File's url is signed and freshly minted on every read, so it can
        neither be stored nor compared. See `WebsiteBuilderContentType.image_write_value`.
        """
        return (await serialize(self, ["website_og_image"])).get("website_og_image") or None

    @Model.client_callable
    async def builder_payload(self):
        """Everything the page builder needs to open this product's page.

        A product page is TWO records, and the split is the whole point: the shared LAYOUT is
        the storefront template (edit it once, every product gets it), while the name, URL,
        publish state, SEO — and any section belonging to this product alone — are the
        product's. So the builder is handed two section owners and asked to keep them
        distinct: ``sections_owner`` is where a NEW section goes by default (this product),
        and ``shared_sections_owner`` is the template every product is drawn from.
        """
        Website = get_model("Website")
        website = (
            await Website.filter(is_default=True).first() or await Website.filter().order_by("id ASC").first()
        )

        template_page = await website.get_template_page("product") if website else None

        return {
            "id": self.id,
            "name": self.name,
            "slug": self.website_slug or "",
            "website": (
                {"id": website.id, "identifier": website.identifier, "name": website.name} if website else None
            ),
            # The storefront resolves a product by slug, falling back to its id — so a
            # product whose slug hasn't been generated yet still previews as itself.
            "preview_path": f"/shop/product/{self.website_slug or self.id}",
            # New sections land on the PRODUCT. Adding a size chart to one garment is the
            # ordinary case and must not touch the other products; contributing a band to
            # every product page is the rarer, deliberate one, so it is offered beside it
            # rather than being what a click does silently. (The reverse default is what
            # this screen used to do, with no way to tell before the fact.)
            "sections_owner": {"field": "product", "id": self.id},
            "shared_sections_owner": {"field": "page", "id": template_page.id if template_page else None},
            # The builder is opened FROM a product, shows that product in the preview and
            # binds its settings panel to it — so nothing about the screen says the shared
            # sections belong to a layout every other product is drawn with too. Deleting
            # Reviews there empties it on the whole shop.
            #
            # Deliberately no product count: "every product" is the decision, and a number
            # would only be precision that can be wrong (publishing is not per-website, and a
            # count read here is not pinned to the storefront's company the way the shop's own
            # reads are) bought with a COUNT on every open.
            "shared_layout": {
                "name": t("Product Page"),
                "note": t(
                    "The shared sections are the Product Page layout — every product on this "
                    "site is drawn with them, so removing or reordering one changes every "
                    "product page. Sections you add to this product appear on it alone."
                ),
            },
            # What the "Add Section" scope chooser offers. `owner` names which of the two
            # owners above the new section is written against.
            "section_scopes": [
                {
                    "key": "local",
                    "owner": "sections_owner",
                    "label": t("This product only"),
                    "hint": t("The section appears on this product's page and no other."),
                    "default": True,
                },
                {
                    "key": "shared",
                    "owner": "shared_sections_owner",
                    "label": t("All product pages"),
                    "hint": t("The section is added to the shared layout every product uses."),
                },
            ],
            "publish": {"kind": "switch", "value": bool(self.website_published)},
            "seo": {
                "meta_title": self.website_meta_title or "",
                "meta_description": self.website_meta_description or "",
                "og_image": await self._og_image_ref(),
                "noindex": bool(self.website_seo_noindex),
            },
            # What the page emits when the overrides are empty — shown as placeholders so an
            # empty box reads as "automatic", not "missing".
            "seo_placeholders": {
                "meta_title": automatic_page_title(self.name, website.name if website else None, is_home=False),
                "meta_description": self.website_short_description or "",
            },
            "labels": {"name": t("Product Name"), "slug_placeholder": "my-product"},
        }

    @Model.client_callable
    async def builder_resolve(cls, website_id, path):
        """The product at /shop/product/<slug-or-id>, or None.

        The storefront serves this path by slug and falls back to the id, so both forms a
        visitor can arrive by resolve here too.
        """
        parts = [p for p in (path or "").split("?")[0].split("#")[0].strip("/").split("/") if p]
        if len(parts) != 3 or parts[0] != "shop" or parts[1] != "product":
            return None
        handle = parts[2]
        product = await cls.filter(website_slug__eq=handle).first()
        if not product and handle.isdigit():
            product = await cls.filter(id=int(handle)).first()
        return {"id": product.id} if product else None

    @Model.client_callable
    async def builder_save_settings(self, values):
        """Write the builder's settings panel back onto this product."""
        vals = {
            "name": values.get("name"),
            "website_slug": values.get("slug") or "",
            "website_meta_title": values.get("meta_title") or "",
            "website_meta_description": values.get("meta_description") or "",
            "website_published": bool(values.get("publish")),
            "website_seo_noindex": bool(values.get("noindex")),
        }
        # The picked reference goes back as it came, so a save that did not touch the image
        # stores the attachment it already names instead of fetching a second copy of it.
        vals["website_og_image"] = get_model("WebsiteBuilderContentType").image_write_value(
            values.get("og_image")
        )
        await self.update(**vals)
        return {"ok": True}

    async def _unique_slug(cls, base_slug):
        """Ensure slug is unique, appending -2, -3, etc. if needed."""
        slug = base_slug
        counter = 1
        while True:
            existing = await cls.filter(website_slug=slug).first()
            if not existing:
                return slug
            counter += 1
            slug = f"{base_slug}-{counter}"
