# SPDX-License-Identifier: Apache-2.0
"""This module's `web` extension must reach the composed controller, with no other app present.

The website module serves the homepage and every CMS page by overriding `root` and
`render_page` on the shared `web` controller. Those overrides only run if this module's class
is in the per-database composed MRO — and composition filters contributors by installed
module, so an attribution mistake anywhere can remove it.

It did. Core's base `web` controller was recorded as belonging to `portal`, because portal
imports from core's route file at module level and attribution used to follow whichever module
was importing. On a database without portal the base was filtered out, nothing composed under
`web`, and requests fell back to the core-only class: the homepage answered a redirect to the
backend app and every published CMS page answered 404. A site with website + blog installed —
the ordinary shape of a marketing site — was simply dead, with nothing misconfigured.

`core/tests/test_controller_attribution.py` pins the attribution rule itself. This pins the
consequence the rule exists to protect, from the side that actually serves the pages, and with
a module set that deliberately excludes portal.

Run: ./fullfinity-server -c config.yaml test --module website -k extension_reaches_mro
"""

from fullfinity.engine.controller import compose_controllers_for_db
from fullfinity.engine.testing import TestCase


class TestWebExtensionReachesMro(TestCase):
    async def test_website_serves_pages_without_portal_installed(self):
        composed = compose_controllers_for_db(
            "website_mro_probe", {"core", "website"}
        ).get("web")

        self.assertIsNotNone(
            composed,
            "no `web` controller composed for core + website — every request would fall back "
            "to the core-only class, so the homepage would redirect to /app and every CMS "
            "page would answer 404.",
        )

        mro = [klass.__module__ for klass in composed.__mro__]
        self.assertTrue(
            any("website.routes.web_website" in name for name in mro),
            "this module's web controller is absent from the composed MRO, so its `root` and "
            f"`render_page` overrides never run and no page is served. MRO: {mro}",
        )

    async def test_the_overrides_that_serve_pages_come_from_this_module(self):
        """Presence in the MRO is not enough — this module's own methods must WIN.

        `root` and `render_page` both exist on core's base, so a composition that put the base
        ahead of this module would resolve to core's versions and still look composed. The
        redirect-to-/app behaviour is exactly core's `root`, which is what the failure looked
        like, so the check is which class the attribute actually resolves to.
        """
        composed = compose_controllers_for_db(
            "website_mro_order_probe", {"core", "website"}
        ).get("web")
        self.assertIsNotNone(composed, "no `web` controller composed for core + website")

        for method in ("root", "render_page"):
            owner = None
            for klass in composed.__mro__:
                if method in vars(klass):
                    owner = klass.__module__
                    break
            self.assertIn(
                "website.routes.web_website",
                owner or "",
                f"`{method}` resolves to {owner!r} rather than this module's override, so the "
                "website is not the thing answering public requests.",
            )
