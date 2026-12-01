# SPDX-License-Identifier: Apache-2.0
"""A shop category with no Website is shared by every website's shop.

The category grid listed a blank-website category while the sidebar hid it and its own
page answered 404, because the sidebar and the page filtered on `website=<this site>`.
Blank means shared, as for all master data; `EcommerceCategory.shown_on` is the one
answer, and every surface reads it.
"""

import inspect

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase


class TestShopCategoryWebsiteScope(TestCase):
    requires_modules = ["ecommerce"]

    async def test_a_blank_website_category_is_shown_on_every_website(self):
        Website = get_model("Website")
        EcommerceCategory = get_model("EcommerceCategory")
        with elevate():
            here = await Website.filter().first()
            elsewhere = await Website.create(name="Scope Test Elsewhere", domain="scope-elsewhere.example")
            shared = await EcommerceCategory.create(name="Scope Shared", slug="scope-shared", published=True)
            own = await EcommerceCategory.create(
                name="Scope Own", slug="scope-own", published=True, website=here.id
            )
            foreign = await EcommerceCategory.create(
                name="Scope Foreign", slug="scope-foreign", published=True, website=elsewhere.id
            )
            shown = {
                c.id
                for c in await EcommerceCategory.filter(
                    EcommerceCategory.shown_on(here.id), id__in=[shared.id, own.id, foreign.id]
                ).all()
            }
        self.assertEqual(shown, {shared.id, own.id})

    def test_no_shop_surface_filters_categories_on_its_own_website_only(self):
        from fullfinity.modules.ecommerce.routes import shop

        source = inspect.getsource(shop)
        self.assertNotIn("published=True, website=website.id", source)
        for name in ("_render_shop_catalog", "shop_api_categories"):
            method = getattr(shop.EcommerceShopController, name)
            self.assertIn("shown_on", inspect.getsource(method), name)
