# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `split_product_page_sections` data ledger entry.

The product page used to be one locked block carrying the description, the reviews and the
recently-viewed strip, with checkboxes to hide them. It is now the product's core plus four
ordinary sections a merchant can reorder, remove, or build around.

What has to survive the split, and is proven here: a store that had turned a block OFF does
not get it back; sections the merchant had already arranged below the core stay below it, in
their own order; and replaying the hook changes nothing.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k ProductPageSplit
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.ecommerce.migrations import split_product_page_sections

NEW_SECTIONS = [
    "ecommerce_product_description",
    "ecommerce_product_reviews",
    "ecommerce_product_related",
    "ecommerce_product_recently_viewed",
]


class ProductPageSplitBase(TestCase):
    _seq = 0

    async def _legacy_product_page(self, core_settings=None):
        """A product page as it looked before the split: one locked core, nothing else."""
        Website = get_model("Website")
        WebPage = get_model("WebPage")
        Company = get_model("Company")
        WebsitePageSection = get_model("WebsitePageSection")

        company = await Company.filter().first()
        if not company:
            return None, None

        ProductPageSplitBase._seq += 1
        n = ProductPageSplitBase._seq
        website = await Website.create(name=f"Split Store {n}", code=f"split-store-{n}", company=company)
        page = await WebPage.create(
            name="Product Page", slug="__product__", website=website, page_type="product", published=True
        )
        core = await WebsitePageSection.create_from_template(
            template_identifier="ecommerce_product_details",
            page_id=page.id,
            order=1,
        )
        if core_settings is not None:
            await core.update(settings_data=core_settings)
        return page, core

    async def _sections(self, page):
        WebsitePageSection = get_model("WebsitePageSection")
        rows = await WebsitePageSection.filter(page__id__eq=page.id).order_by("order ASC").all()
        return [(row.template_identifier, row.order) for row in rows]


class TestProductPageSplit(ProductPageSplitBase):
    async def test_seeds_the_full_stack_under_the_core(self):
        page, core = await self._legacy_product_page()
        if not page:
            self.skipTest("no company fixture")

        await split_product_page_sections(self.env)

        self.assertEqual(
            await self._sections(page),
            [
                ("ecommerce_product_details", 1),
                ("ecommerce_product_description", 2),
                ("ecommerce_product_reviews", 3),
                ("ecommerce_product_related", 4),
                ("ecommerce_product_recently_viewed", 5),
            ],
        )

    async def test_a_block_turned_off_stays_off(self):
        """The old checkboxes were the merchant's decision, and the split honours it."""
        page, core = await self._legacy_product_page(
            core_settings={"show_breadcrumb": True, "show_reviews": False, "show_recently_viewed": False}
        )
        if not page:
            self.skipTest("no company fixture")

        await split_product_page_sections(self.env)

        identifiers = [identifier for identifier, _order in await self._sections(page)]
        self.assertNotIn("ecommerce_product_description", identifiers)
        self.assertNotIn("ecommerce_product_reviews", identifiers)
        self.assertNotIn("ecommerce_product_recently_viewed", identifiers)
        # Related Products is new, so there was no decision to honour — it is seeded either way.
        self.assertIn("ecommerce_product_related", identifiers)

    async def test_dead_settings_are_dropped_from_the_core(self):
        page, core = await self._legacy_product_page(
            core_settings={"show_breadcrumb": False, "show_reviews": True, "show_recently_viewed": True}
        )
        if not page:
            self.skipTest("no company fixture")

        await split_product_page_sections(self.env)

        WebsitePageSection = get_model("WebsitePageSection")
        core = await WebsitePageSection.filter(id=core.id).first()
        self.assertEqual(core.settings_data, {"show_breadcrumb": False})

    async def test_merchant_sections_below_the_core_stay_below_it(self):
        page, core = await self._legacy_product_page()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        Template = get_model("WebsiteSectionTemplate")
        banner = await Template.filter(identifier="ecommerce_promo_banner").first()
        if not banner:
            self.skipTest("promo banner template not seeded")
        await WebsitePageSection.create_from_template(
            template_identifier=banner.identifier, page_id=page.id, order=2
        )

        await split_product_page_sections(self.env)

        ordered = await self._sections(page)
        positions = {identifier: order for identifier, order in ordered}
        self.assertEqual(positions["ecommerce_product_details"], 1)
        # Pushed down by the four inserted sections, still the last thing on the page.
        self.assertEqual(positions["ecommerce_promo_banner"], 6)
        self.assertLess(positions["ecommerce_product_recently_viewed"], positions["ecommerce_promo_banner"])

    async def test_runs_before_its_own_section_templates_exist(self):
        """The ledger replays BEFORE the module's data/ folder is imported.

        So on the very upgrade that ships them, the four WebsiteSectionTemplate rows this
        split introduces do not exist yet. Reading them raised "Template not found" and rolled
        the whole upgrade back — the hook has to stand on its own. It can: a section stores its
        identifier and its settings, and the template is resolved at render time.
        """
        page, core = await self._legacy_product_page()
        if not page:
            self.skipTest("no company fixture")

        # Remove the templates to reproduce the state replay actually runs in.
        Template = get_model("WebsiteSectionTemplate")
        shipped = await Template.filter(identifier__in=NEW_SECTIONS).all()
        await Template.delete(shipped)

        await split_product_page_sections(self.env)

        self.assertEqual(
            [identifier for identifier, _order in await self._sections(page)],
            ["ecommerce_product_details"] + NEW_SECTIONS,
        )

    async def test_replay_is_a_no_op(self):
        page, core = await self._legacy_product_page()
        if not page:
            self.skipTest("no company fixture")

        await split_product_page_sections(self.env)
        before = await self._sections(page)
        await split_product_page_sections(self.env)

        self.assertEqual(await self._sections(page), before)

    async def test_a_page_without_the_core_is_untouched(self):
        """The hook keys on the product core, so an ordinary page is not in scope."""
        Website = get_model("Website")
        WebPage = get_model("WebPage")
        Company = get_model("Company")
        WebsitePageSection = get_model("WebsitePageSection")

        company = await Company.filter().first()
        if not company:
            self.skipTest("no company fixture")

        website = await Website.create(name="Plain Store", code="plain-store", company=company)
        page = await WebPage.create(name="About", slug="about-split", website=website)
        await WebsitePageSection.create_from_template(
            template_identifier="ecommerce_promo_banner", page_id=page.id, order=1
        )

        await split_product_page_sections(self.env)

        self.assertEqual(await self._sections(page), [("ecommerce_promo_banner", 1)])
