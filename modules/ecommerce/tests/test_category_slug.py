# SPDX-License-Identifier: Apache-2.0
"""A shop category takes its address from its name on every path, and a rename keeps it.

Run: ./fullfinity-server -c config.yaml test --module ecommerce -k test_category_slug
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class CategorySlugTest(TestCase):
    async def test_slug_from_name(self):
        Category = get_model("EcommerceCategory")
        category = (await Category.create(name="Garden Tools"))[0]
        self.assertEqual((category.slug, category.full_path), ("garden-tools", "garden-tools"))

        given = (await Category.create(name="Kitchen", slug="cookware"))[0]
        self.assertEqual(given.slug, "cookware")

        await category.update(name="Garden & Outdoor Tools")
        fresh = await Category.filter(id=category.id).first()
        self.assertEqual(fresh.slug, "garden-tools", "a rename moved the category's URL")

    async def test_slug_on_the_form(self):
        on_form = await get_model("EcommerceCategory").new({"name": "Summer Sale"})
        on_form, _changed = await on_form.trigger_ui_effects("name")
        self.assertEqual(on_form.slug, "summer-sale")
