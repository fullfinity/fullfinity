# SPDX-License-Identifier: Apache-2.0
"""A storefront prices against its OWN company, on every page that prices.

``sale_price`` and ``currency`` are ``company_scoped``, so their value depends on which
company the read resolves against — and an anonymous visitor carries no company selection at
all. ``apply_website_company`` is what pins the render to the site's company; a page that
forgets it resolves prices against whichever company answers first.

Nothing raises when that happens. The page renders, the price is simply a different company's
number — which is why the catalogue and the product detail page disagreeing went unnoticed:
the grid pinned, the detail page did not, and the same product could carry two prices on one
visit. ``elevate()`` does not cover this; it lifts permissions, not company isolation.

These assert against the SOURCE rather than by rendering, because the failure is not an error
to catch: an unpinned route returns a perfectly good page carrying the wrong company's price.
What can be checked is that the thing which prevents it is still there.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k StorefrontCompanyPin
"""

import inspect

from fullfinity.engine.testing import TestCase


class TestStorefrontCompanyPin(TestCase):
    def _controller_source(self, name):
        from fullfinity.modules.ecommerce.routes.shop import EcommerceShopController

        return inspect.getsource(getattr(EcommerceShopController, name))

    def _module_source(self, name):
        from fullfinity.modules.ecommerce.routes import shop

        return inspect.getsource(getattr(shop, name))

    def test_catalogue_pins(self):
        self.assertIn("apply_website_company", self._controller_source("_render_shop_catalog"))

    def test_product_detail_pins(self):
        # The one that did not, and the reason this file exists: the grid priced under the
        # storefront's company and the product's own page under whatever answered first.
        self.assertIn("apply_website_company", self._controller_source("_render_shop_product"))

    def test_builder_preview_providers_pin(self):
        """The page builder renders the same priced sections, so it needs the same pin."""
        self.assertIn("apply_website_company", self._module_source("build_shop_grid_preview_context"))
        self.assertIn("apply_website_company", self._module_source("build_product_preview_context"))
