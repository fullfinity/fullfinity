# SPDX-License-Identifier: Apache-2.0
"""Every product-page section renders.

Splitting one block into five means five templates that can each fail on their own, and a
Jinja error in a section surfaces as a 500 on a live storefront — or, in the builder's
in-place preview, as a silently sparse band. This drives the real preview path
(``WebsitePageSection.render_preview``), which resolves the template, calls the section's
declared ``context_provider``, and renders it. A missing filter, a renamed context key or a
template typo fails here rather than in a shop.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k ProductSectionRender
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.ecommerce.routes.shop import build_product_preview_context

PRODUCT_PAGE_SECTIONS = [
    "ecommerce_product_details",
    "ecommerce_product_description",
    "ecommerce_product_reviews",
    "ecommerce_product_related",
    "ecommerce_product_recently_viewed",
]


class ProductSectionRenderBase(TestCase):
    _seq = 0

    async def _storefront(self):
        """A website with a product page and a published product to render it against."""
        Website = get_model("Website")
        Company = get_model("Company")
        Product = get_model("Product")

        company = await Company.filter().first()
        if not company:
            return None, None

        ProductSectionRenderBase._seq += 1
        n = ProductSectionRenderBase._seq
        website = await Website.create(
            name=f"Render Store {n}", code=f"render-store-{n}", company=company, is_default=True
        )
        product = (
            await Product.create(
                [
                    {
                        "name": f"Render Probe {n}",
                        "website_published": True,
                        "sale_allowed": True,
                        "website_description": "<p>A long description.</p>",
                        "website_short_description": "A short one.",
                    }
                ]
            )
        )[0]
        page = await website.get_template_page("product")
        return website, page


class TestProductSectionRender(ProductSectionRenderBase):
    async def test_the_product_page_seeds_the_whole_stack(self):
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        sections = await WebsitePageSection.filter(page__id__eq=page.id).order_by("order ASC").all()

        self.assertEqual([s.template_identifier for s in sections], PRODUCT_PAGE_SECTIONS)
        # Only the core is locked; the rest are the merchant's to move and remove.
        self.assertTrue(sections[0].locked)
        self.assertFalse(any(s.locked for s in sections[1:]))

    async def test_every_section_renders_without_error(self):
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        sections = await WebsitePageSection.filter(page__id__eq=page.id).all()

        for section in sections:
            result = await section.render_preview()
            self.assertNotIn(
                "error", result,
                f"{section.template_identifier} failed to render: {result.get('error')}",
            )

    async def test_the_core_renders_a_real_product(self):
        """Not a placeholder: the builder shows the layout drawn with live catalogue data.

        Which product is the stand-in is the provider's choice (the catalogue's first), so the
        assertion follows that choice rather than assuming this test's own fixture is it.
        """
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        stand_in = (await build_product_preview_context(website))["product"]

        WebsitePageSection = get_model("WebsitePageSection")
        core = await WebsitePageSection.filter(
            page__id__eq=page.id, template_identifier__eq="ecommerce_product_details"
        ).first()

        result = await core.render_preview()

        self.assertNotIn("error", result)
        self.assertIn(stand_in.name, result["html"])

    async def test_the_description_section_renders_the_description(self):
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        stand_in = (await build_product_preview_context(website))["product"]
        if not stand_in.website_description:
            self.skipTest("the catalogue's first product has no description to render")

        WebsitePageSection = get_model("WebsitePageSection")
        description = await WebsitePageSection.filter(
            page__id__eq=page.id, template_identifier__eq="ecommerce_product_description"
        ).first()

        result = await description.render_preview()

        self.assertNotIn("error", result)
        # The description is raw HTML the merchant authored, so a distinctive fragment of it
        # is what proves it reached the page rather than being escaped or dropped.
        self.assertIn(stand_in.website_description[:40].split("<p>")[-1], result["html"])

    async def test_the_reviews_section_keeps_the_anchor_the_core_links_to(self):
        """The core's rating line links to #reviews; the anchor moved with the section."""
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        reviews = await WebsitePageSection.filter(
            page__id__eq=page.id, template_identifier__eq="ecommerce_product_reviews"
        ).first()

        result = await reviews.render_preview()

        self.assertNotIn("error", result)
        self.assertIn('id="reviews"', result["html"])

    async def test_a_section_with_nothing_to_show_renders_nothing(self):
        """An empty band is worse than no band — related/recently-viewed render blank."""
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        recently_viewed = await WebsitePageSection.filter(
            page__id__eq=page.id, template_identifier__eq="ecommerce_product_recently_viewed"
        ).first()

        result = await recently_viewed.render_preview()

        self.assertNotIn("error", result)
        self.assertEqual(result["html"].strip(), "", "the preview has no browsing trail to show")


class TestSharedLayoutIsDeclared(ProductSectionRenderBase):
    """A product's sections are the shop's, and the builder has to be able to say so.

    The builder opens from one product, previews that product and binds its settings panel to
    it — so removing Reviews looks like a change to this product and is a change to every one.
    The payload is where that gets declared; the builder titles the list after the layout, and
    warns before the delete, off the back of it.
    """

    async def test_a_product_declares_its_layout_as_shared(self):
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        Product = get_model("Product")
        product = await Product.filter(website_published=True).first()
        payload = await product.builder_payload()

        shared = payload.get("shared_layout")
        self.assertIsNotNone(shared, "a product page must announce that its layout is shared")
        self.assertTrue(shared["note"])
        # No record count: "every product" is the decision, and a number here would be
        # precision that can be wrong (publishing is not per-website) bought with a query.
        self.assertNotIn("count_label", shared)
        # The structural bands genuinely belong elsewhere — that is what makes them shared.
        # Which website the payload resolved is its own choice (the default site), so the
        # assertion follows that choice rather than assuming this test's fixture is it.
        Website = get_model("Website")
        resolved_site = await Website.filter(id=payload["website"]["id"]).first()
        shared_page = await resolved_site.get_template_page("product")
        self.assertEqual(payload["shared_sections_owner"]["field"], "page")
        self.assertEqual(payload["shared_sections_owner"]["id"], shared_page.id)

    async def test_a_new_section_belongs_to_the_product_by_default(self):
        """Adding a size chart to one garment must not reach the rest of the catalogue.

        `sections_owner` is where the builder writes a NEW section, so it points at the
        product; contributing a band to every product page stays available, but as the
        explicitly-chosen scope rather than as what a click does silently.
        """
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        Product = get_model("Product")
        product = await Product.filter(website_published=True).first()
        payload = await product.builder_payload()

        self.assertEqual(payload["sections_owner"], {"field": "product", "id": product.id})

        scopes = payload.get("section_scopes") or []
        self.assertEqual([s["key"] for s in scopes], ["local", "shared"])
        default = [s for s in scopes if s.get("default")]
        self.assertEqual(len(default), 1, "exactly one scope is the default")
        self.assertEqual(default[0]["key"], "local")
        self.assertEqual(default[0]["owner"], "sections_owner")
        self.assertEqual(scopes[1]["owner"], "shared_sections_owner")
        # Every scope names itself in words a merchant reads before choosing.
        for scope in scopes:
            self.assertTrue(scope["label"] and scope["hint"])

    async def test_a_product_section_stays_on_that_product(self):
        """The whole point of the product owner: one product's band, on one product.

        Checked as ownership rather than as rendered HTML because that is where it can go
        wrong — a section attached to the shared template page instead of the product would
        render identically on the product it was added from, and wrongly on every other.
        """
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        Product = get_model("Product")
        Layout = get_model("WebPageLayout")
        garment, other = await Product.create(
            [
                {"name": "Chart Probe A", "website_published": True, "sale_allowed": True},
                {"name": "Chart Probe B", "website_published": True, "sale_allowed": True},
            ]
        )

        shared_before = len(await Layout.filter(page=page.id).all())

        await Layout.create(
            name="Size Chart",
            template_identifier="content",
            product=garment.id,
            order=25,
        )

        mine = await Layout.filter(product=garment.id).all()
        self.assertEqual([s.name for s in mine], ["Size Chart"])
        self.assertEqual(await Layout.filter(product=other.id).all(), [])
        # And the shared layout is untouched — a local addition is never an edit of it.
        self.assertEqual(len(await Layout.filter(page=page.id).all()), shared_before)

    async def test_an_ordinary_page_declares_nothing(self):
        """A web page's sections are its own, so the warning would be noise."""
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        WebPage = get_model("WebPage")
        ordinary = await WebPage.create(name="Plain", slug="plain-shared-check", website=website)

        payload = await ordinary.builder_payload()

        self.assertIsNone(payload.get("shared_layout"))
        self.assertEqual(payload["sections_owner"]["id"], ordinary.id)


class TestProductPreviewContext(ProductSectionRenderBase):
    async def test_provider_returns_a_representative_product(self):
        """The builder edits one layout for every product, so the preview picks a stand-in."""
        website, page = await self._storefront()
        if not page:
            self.skipTest("no company fixture")

        context = await build_product_preview_context(website)

        self.assertIsNotNone(context)
        self.assertIsNotNone(context["product"])
        for key in ("reviews", "related_products", "recently_viewed", "add_to_cart_props"):
            self.assertIn(key, context)
