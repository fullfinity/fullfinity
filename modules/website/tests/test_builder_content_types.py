# SPDX-License-Identifier: Apache-2.0
"""
The page builder's content-type registry.

The builder used to know its four editable types by name — a route each, a loader each, and
a branch per type in the preview-URL, section-attach and settings-save paths. These pin the
seam that replaced that: an app DECLARES its type and implements ``builder_payload`` /
``builder_save_settings`` on the model, and the builder reads the declaration.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k test_builder_content_types
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.api.api import execute_method


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestBuilderContentTypeRegistry(TestCase):
    """The registry itself: what it contains, and what it deliberately leaves out."""

    async def test_website_declares_the_page_type(self):
        """The base module seeds the type the builder started as."""
        ContentType = get_model("WebsiteBuilderContentType")

        page_type = await ContentType.filter(identifier="page").first()
        self.assertIsNotNone(page_type, "the website module must declare the 'page' content type")
        self.assertEqual(page_type.model, "WebPage")
        self.assertEqual(page_type.section_field, "page")
        self.assertTrue(page_type.list_in_sidebar)
        self.assertTrue(page_type.can_create)

    async def test_every_declared_type_names_a_real_model(self):
        """A type pointing at a model that doesn't exist would fail only when a user opened it."""
        ContentType = get_model("WebsiteBuilderContentType")

        for content_type in await ContentType.available():
            model = get_model(content_type.model)
            self.assertIsNotNone(model, f"{content_type.identifier} names an unknown model")

    async def test_every_declared_type_implements_the_contract(self):
        """A declaration is a promise the model has to keep — the builder calls these by name.

        The two mandatory halves are payload and save; listing and creating are only called
        for a type that opted into the sidebar, so they are required only there.

        The method names come from a record, so this is one of the few places a dynamic
        lookup is the point rather than a shortcut: the whole question being asked is
        "does the model this row names carry the methods the row promises?".
        """
        ContentType = get_model("WebsiteBuilderContentType")

        for content_type in await ContentType.available():
            model = get_model(content_type.model)
            for method in ("builder_payload", "builder_save_settings"):
                self.assertTrue(
                    callable(getattr(model, method, None)),
                    f"{content_type.model} declares content type '{content_type.identifier}' "
                    f"but does not implement {method}",
                )
            if content_type.list_in_sidebar:
                self.assertTrue(callable(getattr(model, "builder_list", None)))
            if content_type.can_create:
                self.assertTrue(callable(getattr(model, "builder_create", None)))
            # Every type answers for its own public paths, or a link to it in the preview
            # goes nowhere and the click reads as a dead builder.
            self.assertTrue(
                callable(getattr(model, "builder_resolve", None)),
                f"{content_type.model} declares content type '{content_type.identifier}' "
                f"but does not implement builder_resolve, so a preview click on one of its "
                f"pages cannot open it",
            )

    async def test_url_segments_are_unique(self):
        """Two types on one segment would make /page-builder/<segment>/<id> ambiguous."""
        ContentType = get_model("WebsiteBuilderContentType")

        identifiers = [ct.identifier for ct in await ContentType.available()]
        self.assertEqual(len(identifiers), len(set(identifiers)))


class TestWebPageBuilderContract(TestCase):
    """WebPage's own implementation of the contract."""

    async def _create_website_and_page(self, **page_vals):
        Website = get_model("Website")
        WebPage = get_model("WebPage")
        Company = get_model("Company")

        company = await Company.filter().first()
        if not company:
            return None, None

        website = await Website.create(name="Builder Contract Site", code="builder-contract", company=company)
        vals = {"name": "Contract Page", "slug": "contract-page", "website": website}
        vals.update(page_vals)

        # A new site is provisioned with a home page, so asking for the empty slug means
        # that page — a second one at the same URL is refused, and rightly: a site with two
        # root URLs serves whichever row came back first.
        if vals["slug"] == "":
            existing = await WebPage.filter(
                website__id__eq=website[0].id, slug__eq=""
            ).first()
            if existing:
                await existing.update(name=vals["name"])
                return website, existing

        page = await WebPage.create(**vals)
        return website, page

    async def test_payload_carries_the_public_preview_path(self):
        """The path the preview loads is the record's answer, not one rebuilt from the slug."""
        website, page = await self._create_website_and_page()
        if not page:
            self.skipTest("no company fixture")

        payload = await page.builder_payload()

        self.assertEqual(payload["preview_path"], "/contract-page")
        self.assertEqual(payload["sections_owner"], {"field": "page", "id": page.id})
        self.assertEqual(payload["website"]["id"], website.id)

    async def test_home_page_previews_at_the_site_root(self):
        """An empty slug is the home page, not an empty path."""
        website, page = await self._create_website_and_page(name="Home", slug="")
        if not page:
            self.skipTest("no company fixture")

        payload = await page.builder_payload()

        self.assertEqual(payload["preview_path"], "/")

    async def test_save_settings_round_trips(self):
        website, page = await self._create_website_and_page()
        if not page:
            self.skipTest("no company fixture")

        await page.builder_save_settings(
            {
                "name": "Renamed Page",
                "slug": "renamed-page",
                "meta_title": "Meta",
                "meta_description": "Description",
                "og_image": "https://example.com/a.png",
                "publish": True,
                "noindex": True,
            }
        )

        WebPage = get_model("WebPage")
        page = await WebPage.filter(id=page.id).first()
        self.assertEqual(page.name, "Renamed Page")
        self.assertEqual(page.slug, "renamed-page")
        self.assertEqual(page.meta_title, "Meta")
        self.assertTrue(page.published)
        self.assertTrue(page.seo_noindex)

    async def test_builder_list_returns_the_websites_pages(self):
        website, page = await self._create_website_and_page()
        if not page:
            self.skipTest("no company fixture")

        WebPage = get_model("WebPage")
        rows = await WebPage.builder_list(website.id)

        self.assertIn(page.id, [row["id"] for row in rows])

    async def test_builder_create_makes_an_unpublished_page(self):
        website, page = await self._create_website_and_page()
        if not page:
            self.skipTest("no company fixture")

        WebPage = get_model("WebPage")
        created = await WebPage.builder_create(website.id, "Brand New", "brand-new")

        self.assertEqual(created["slug"], "brand-new")
        new_page = await WebPage.filter(id=created["id"]).first()
        self.assertFalse(new_page.published, "a page created in the builder starts unpublished")


class TestBuilderContractOverTheRealEndpoint(TestCase):
    """The builder reaches these methods over ``/api/execute``, so that is what gets pinned.

    Calling them in Python proves the logic and nothing about the dispatch — and the two
    class-level ones are dispatched by a different branch of the endpoint (no ``ids``, kwargs
    lifted out of ``request_body``) than the record-level ones. A mistake there fails only in
    a browser, which is exactly the gap a direct-call test leaves open.
    """

    async def _website_and_page(self):
        Website = get_model("Website")
        WebPage = get_model("WebPage")
        Company = get_model("Company")

        company = await Company.filter().first()
        if not company:
            return None, None
        website = await Website.create(name="Endpoint Site", code="endpoint-site", company=company)
        page = await WebPage.create(name="Endpoint Page", slug="endpoint-page", website=website)
        return website, page

    async def test_payload_and_save_dispatch_on_a_record(self):
        website, page = await self._website_and_page()
        if not page:
            self.skipTest("no company fixture")

        response = await execute_method(
            class_name="WebPage",
            method_name="builder_payload",
            request=_Req({"ids": [page.id]}),
        )
        payload = response["result"]
        self.assertEqual(payload["preview_path"], "/endpoint-page")

        await execute_method(
            class_name="WebPage",
            method_name="builder_save_settings",
            request=_Req({"ids": [page.id], "request_body": {"values": {"name": "Via Endpoint", "slug": "via-endpoint"}}}),
        )
        page = await get_model("WebPage").filter(id=page.id).first()
        self.assertEqual(page.name, "Via Endpoint")

    async def test_list_and_create_dispatch_without_ids(self):
        website, page = await self._website_and_page()
        if not page:
            self.skipTest("no company fixture")

        response = await execute_method(
            class_name="WebPage",
            method_name="builder_list",
            request=_Req({"request_body": {"website_id": website.id}}),
        )
        self.assertIn(page.id, [row["id"] for row in response["result"]])

        response = await execute_method(
            class_name="WebPage",
            method_name="builder_create",
            request=_Req({"request_body": {"website_id": website.id, "name": "Endpoint New", "slug": "endpoint-new"}}),
        )
        created = response["result"]
        self.assertEqual(created["slug"], "endpoint-new")

    async def test_the_private_helpers_are_not_reachable(self):
        """A leading underscore is not a naming convention here — the endpoint refuses it."""
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            await execute_method(
                class_name="WebPage",
                method_name="_reserved_top_segments",
                request=_Req({}),
            )


class TestSectionAttachesThroughItsOwner(TestCase):
    """``create_from_template`` takes the owning relation by name, so a new type adds no branch."""

    async def _fixtures(self):
        Website = get_model("Website")
        WebPage = get_model("WebPage")
        Company = get_model("Company")
        Template = get_model("WebsiteSectionTemplate")

        company = await Company.filter().first()
        if not company:
            return None, None, None

        website = await Website.create(name="Owner Test Site", code="owner-test", company=company)
        page = await WebPage.create(name="Owner Test Page", slug="owner-test-page", website=website)

        template = await Template.filter(identifier="owner_test_section").first()
        if not template:
            template = await Template.create(
                name="Owner Test Section",
                identifier="owner_test_section",
                template="<div>{{ settings.heading }}</div>",
                schema=[{"type": "text", "id": "heading", "label": "Heading"}],
                default_settings={"heading": "Welcome"},
                category="Hero",
            )
        return website, page, template

    async def test_owner_field_attaches_the_section(self):
        website, page, template = await self._fixtures()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        section = await WebsitePageSection.create_from_template(
            template_identifier=template.identifier,
            owner_field="page",
            owner_id=page.id,
        )

        self.assertEqual(section.page_id, page.id)
        self.assertEqual(section.template_identifier, "owner_test_section")

    async def test_page_id_still_works(self):
        """The shorthand that predates the registry stays supported — install hooks use it."""
        website, page, template = await self._fixtures()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        section = await WebsitePageSection.create_from_template(
            template_identifier=template.identifier,
            page_id=page.id,
        )

        self.assertEqual(section.page_id, page.id)

    async def test_order_counts_within_the_owner(self):
        """A record's third block is third among ITS blocks, not among every page's."""
        website, page, template = await self._fixtures()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        first = await WebsitePageSection.create_from_template(
            template_identifier=template.identifier, owner_field="page", owner_id=page.id
        )
        second = await WebsitePageSection.create_from_template(
            template_identifier=template.identifier, owner_field="page", owner_id=page.id
        )

        self.assertEqual(first.order, 1)
        self.assertEqual(second.order, 2)

    async def test_an_owner_is_required(self):
        website, page, template = await self._fixtures()
        if not page:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        with self.assertRaises(ValueError):
            await WebsitePageSection.create_from_template(template_identifier=template.identifier)


class TestPreviewNavigationRoundTrip(TestCase):
    """A path the preview publishes must be a path the builder can open again.

    This is the whole of preview navigation: the site is browsed the way a visitor browses
    it, and every link lands on the record behind the page. It only works if `builder_resolve`
    is the exact inverse of the `preview_path` in `builder_payload` — write them apart and a
    click silently opens nothing, or worse, the wrong record.
    """

    async def _site(self):
        Website = get_model("Website")
        Company = get_model("Company")
        company = await Company.filter().first()
        if not company:
            return None
        return await Website.create(name="Nav Site", code="nav-site", company=company)

    async def test_a_page_resolves_from_the_path_it_publishes(self):
        website = await self._site()
        if not website:
            self.skipTest("no company fixture")
        WebPage = get_model("WebPage")
        page = await WebPage.create(name="Pricing", slug="pricing", website=website)
        page = page[0]

        path = (await page.builder_payload())["preview_path"]
        hit = await WebPage.builder_resolve(website.id, path)

        self.assertEqual(hit, {"id": page.id}, f"a click on {path} opened {hit}")

    async def test_the_home_page_resolves_from_the_site_root(self):
        """'/' is the emptiest path there is and the one every site's menu links first."""
        website = await self._site()
        if not website:
            self.skipTest("no company fixture")
        WebPage = get_model("WebPage")
        # The site was provisioned with a home page; creating a second is refused, because a
        # site with two root URLs serves whichever row came back first.
        home = await WebPage.filter(website__id__eq=website.id, slug__eq="").first()
        self.assertIsNotNone(home, "the site was created without a home page")

        hit = await WebPage.builder_resolve(website.id, "/")

        self.assertEqual(hit, {"id": home.id})

    async def test_a_query_string_or_fragment_does_not_hide_the_page(self):
        """Menus ship links like /pricing#plans and /pricing?ref=nav — same page."""
        website = await self._site()
        if not website:
            self.skipTest("no company fixture")
        WebPage = get_model("WebPage")
        page = await WebPage.create(name="Plans", slug="plans", website=website)
        page = page[0]

        for path in ("/plans", "/plans/", "/plans#tiers", "/plans?ref=nav"):
            hit = await WebPage.builder_resolve(website.id, path)
            self.assertEqual(hit, {"id": page.id}, f"{path} did not resolve to the page")

    async def test_a_path_this_type_does_not_serve_is_refused(self):
        """A type that guesses would claim another app's URL and open the wrong record."""
        website = await self._site()
        if not website:
            self.skipTest("no company fixture")
        WebPage = get_model("WebPage")

        self.assertIsNone(await WebPage.builder_resolve(website.id, "/blog/some-post"))
        self.assertIsNone(await WebPage.builder_resolve(website.id, "/nothing-here"))

    async def test_another_site_page_is_not_reachable(self):
        """Sites share a builder; a path is only ever resolved against the site being edited."""
        first = await self._site()
        if not first:
            self.skipTest("no company fixture")
        Website = get_model("Website")
        Company = get_model("Company")
        company = await Company.filter().first()
        second = await Website.create(name="Other Site", code="other-site", company=company)

        WebPage = get_model("WebPage")
        page = await WebPage.create(name="Terms", slug="terms", website=second)

        self.assertIsNone(await WebPage.builder_resolve(first.id, "/terms"))
