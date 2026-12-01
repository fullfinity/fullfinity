# SPDX-License-Identifier: Apache-2.0
"""Which site a request belongs to, and the ways that used to be answered wrongly in silence.

Three failures are pinned here, and none of them raised anything at the time:

1. **A second company's site was unreachable.** `Website` declares a `company`, so an
   ordinary read of it is filtered to the companies the READER has selected. On a public
   request the reader is the guest user, whose allowed companies are seeded to the install
   company and have nothing to do with the host in the address bar. Every fallback in the
   chain was filtered the same way, so the visitor was not shown an error — they were shown
   the FIRST company's homepage, on the second company's domain.

2. **`www.example.com` and `example.com` were different sites.** Matching was one exact
   string against the Host header, so configuring one and being visited on the other fell
   through to the default site and served it successfully.

3. **A page could be served from the wrong site.** With no site resolved, the catch-all
   looked up the slug across every site and served whichever row came back first.

Run: ./fullfinity-server -c config.yaml test --module website -k multi_website_routing
"""

from starlette.datastructures import URL

from fullfinity.engine.base import ValidationError, env_ctx, get_model
from fullfinity.engine.testing import TestCase


class _Req:
    """Enough of a Request for the routing path: headers, query params, a real URL."""

    def __init__(self, host="", path="/", **params):
        self.headers = {"host": host}
        self.query_params = params
        self.url = URL(f"http://{host or 'testserver'}{path}")


class _RoutingCase(TestCase):
    def _controller(self):
        # Composed as the router composes it: website `__inherit__`s core's WebController,
        # which owns `_group_names`.
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    async def _company(self, name):
        return (await get_model("Company").create(name=name))[0]

    async def _site(self, name, domain, company, **extra):
        return (
            await get_model("Website").create(
                name=name, domain=domain, company=company.id, active=True, **extra
            )
        )[0]

    async def _first_company(self):
        company = await get_model("Company").filter().first()
        assert company, "the fixture set needs at least one company"
        return company


class TestCompanyScopeDoesNotHideASite(_RoutingCase):
    async def test_for_host_crosses_companies_on_its_own(self):
        """The primitive must not depend on its caller having wrapped it.

        `for_host` is the answer to "which site owns this host", and that question is not
        the caller's company — so a version that only worked inside someone else's
        `any_company()` block would silently return None in exactly the case it exists for.
        """
        env = env_ctx.get()
        company_a = await self._first_company()
        company_b = await self._company("Primitive Co B")
        site_b = await self._site("Primitive Site B", "primitive-b.example.com", company_b)

        original = env.active_company_ids
        try:
            env.active_company_ids = [company_a.id]
            resolved = await get_model("Website").for_host("primitive-b.example.com")
        finally:
            env.active_company_ids = original

        self.assertIsNotNone(
            resolved, "for_host was scoped to the reader's company and found nothing"
        )
        self.assertEqual(resolved.id, site_b.id)

    async def test_a_second_companys_site_resolves_by_host(self):
        """The original defect, stated as the visitor experiences it."""
        env = env_ctx.get()
        company_a = await self._first_company()
        company_b = await self._company("Routing Co B")
        site_b = await self._site("Routing Site B", "routing-b.example.com", company_b)

        original = env.active_company_ids
        try:
            # Exactly what the middleware installs for a visitor: the guest user's own
            # allowed companies, which know nothing about the host being requested.
            env.active_company_ids = [company_a.id]
            resolved = await self._controller()._resolve_website_for_request(
                _Req(host="routing-b.example.com")
            )
        finally:
            env.active_company_ids = original

        self.assertIsNotNone(
            resolved, "a visitor scoped to company A could not reach company B's website"
        )
        self.assertEqual(resolved.id, site_b.id)

    async def test_resolution_pins_the_request_to_the_sites_company(self):
        """Resolving is only half of it — everything downstream must follow the site too.

        Without this, the site resolves but the request goes on reading products, pricelists
        and journals as the visitor's own company, and a storefront order is stamped with it.
        """
        env = env_ctx.get()
        company_a = await self._first_company()
        company_b = await self._company("Routing Co B Pin")
        await self._site("Routing Site B Pin", "routing-b-pin.example.com", company_b)

        original_selection = env.active_company_ids
        original_acting = env.company_id
        try:
            env.active_company_ids = [company_a.id]
            await self._controller()._get_website_for_request(
                _Req(host="routing-b-pin.example.com")
            )
            self.assertEqual(
                env.company_id,
                company_b.id,
                "the request kept acting for the visitor's company, not the site's",
            )
            self.assertEqual(env.active_company_ids, {company_b.id})
        finally:
            env.active_company_ids = original_selection
            env.enter_company(original_acting)


class TestHostNormalization(_RoutingCase):
    async def test_normalize_host_reduces_what_people_actually_type(self):
        Website = get_model("Website")
        cases = {
            "example.com": "example.com",
            "EXAMPLE.com": "example.com",
            "example.com:8000": "example.com",
            "https://example.com/": "example.com",
            "http://example.com/some/path?x=1": "example.com",
            "  example.com  ": "example.com",
            # A fully-qualified name's trailing dot is not part of the name.
            "example.com.": "example.com",
            "user:pw@example.com": "example.com",
            "[::1]:8000": "::1",
            "": "",
            None: "",
        }
        for raw, expected in cases.items():
            self.assertEqual(
                Website.normalize_host(raw), expected, f"normalize_host({raw!r})"
            )

    async def test_host_variants_pair_apex_and_www_in_both_directions(self):
        Website = get_model("Website")
        self.assertEqual(
            Website.host_variants("example.com"), ["example.com", "www.example.com"]
        )
        self.assertEqual(
            Website.host_variants("www.example.com"), ["www.example.com", "example.com"]
        )
        self.assertEqual(Website.host_variants(""), [])

    async def test_a_visitor_on_the_apex_reaches_a_www_site(self):
        company = await self._first_company()
        site = await self._site("Www Site", "www.wwwtest.example.com", company)

        resolved = await get_model("Website").for_host("wwwtest.example.com")
        self.assertIsNotNone(resolved, "the apex did not reach the www site")
        self.assertEqual(resolved.id, site.id)

    async def test_a_visitor_on_www_reaches_an_apex_site(self):
        company = await self._first_company()
        site = await self._site("Apex Site", "apextest.example.com", company)

        resolved = await get_model("Website").for_host("www.apextest.example.com")
        self.assertIsNotNone(resolved, "www did not reach the apex site")
        self.assertEqual(resolved.id, site.id)

    async def test_an_exact_match_beats_the_www_variant(self):
        """Two sites really can be configured as the apex and the www, and then the
        equivalence must not overrule what was deliberately set up."""
        company = await self._first_company()
        apex = await self._site("Split Apex", "split.example.com", company)
        www = await self._site("Split Www", "www.split.example.com", company)

        self.assertEqual((await get_model("Website").for_host("split.example.com")).id, apex.id)
        self.assertEqual(
            (await get_model("Website").for_host("www.split.example.com")).id, www.id
        )

    async def test_a_pasted_url_is_stored_as_a_bare_host(self):
        """Otherwise the stored value can never equal a Host header and the site is dark."""
        company = await self._first_company()
        site = await self._site("Pasted Site", "https://pasted.example.com/", company)
        self.assertEqual(site.domain, "pasted.example.com")


class TestDomainAliases(_RoutingCase):
    async def test_an_alias_row_resolves_the_site(self):
        company = await self._first_company()
        site = await self._site("Alias Site", "alias-main.example.com", company)
        await get_model("WebsiteDomain").create(
            website=site.id, host="alias-other.example.com"
        )

        resolved = await get_model("Website").for_host("alias-other.example.com")
        self.assertIsNotNone(resolved, "an alias did not reach its site")
        self.assertEqual(resolved.id, site.id)

    async def test_an_alias_redirects_to_the_main_domain(self):
        company = await self._first_company()
        site = await self._site("Canonical Site", "canonical.example.com", company)
        await get_model("WebsiteDomain").create(website=site.id, host="vanity.example.com")

        self.assertEqual(
            site.canonical_redirect_host("vanity.example.com"), "canonical.example.com"
        )
        self.assertFalse(await site.alias_serves_in_place("vanity.example.com"))

    async def test_an_alias_can_be_served_in_place(self):
        company = await self._first_company()
        site = await self._site("Staging Site", "live.example.com", company)
        await get_model("WebsiteDomain").create(
            website=site.id, host="staging.example.com", redirect_to_canonical=False
        )

        self.assertTrue(await site.alias_serves_in_place("staging.example.com"))

    async def test_the_main_domain_never_redirects_to_itself(self):
        company = await self._first_company()
        site = await self._site("Self Site", "self.example.com", company)
        self.assertIsNone(site.canonical_redirect_host("self.example.com"))
        self.assertIsNone(site.canonical_redirect_host("SELF.example.com:443"))

    async def test_a_site_with_no_main_domain_redirects_nowhere(self):
        company = await self._first_company()
        site = await self._site("Domainless Site", "", company)
        self.assertIsNone(site.canonical_redirect_host("anything.example.com"))


class TestDomainsAreUnique(_RoutingCase):
    async def test_two_sites_cannot_claim_the_same_domain(self):
        company = await self._first_company()
        await self._site("Claim One", "claimed.example.com", company)
        with self.assertRaises(ValidationError):
            await self._site("Claim Two", "claimed.example.com", company)

    async def test_an_alias_cannot_take_another_sites_domain(self):
        company = await self._first_company()
        owner = await self._site("Owner Site", "owned.example.com", company)
        other = await self._site("Other Site", "other-owner.example.com", company)

        with self.assertRaises(ValidationError):
            await get_model("WebsiteDomain").create(
                website=other.id, host="owned.example.com"
            )
        # And the owner keeps it.
        self.assertEqual((await get_model("Website").for_host("owned.example.com")).id, owner.id)


class TestVisitorsCannotEnumerateDomains(_RoutingCase):
    """A site's alias list is its owner's business, not a public index.

    `ModelAccess` is what `/api/query/<model>` checks, and public and portal users
    authenticate like anyone else — so a read grant here would hand any anonymous visitor
    every hostname on the install and say which site owns each. Nothing needs that grant:
    the two paths that read the model run elevated, because resolving a request is not the
    visitor reading a table. This pins the absence, which is otherwise one well-meaning
    copy-paste from the grants above it away from coming back.
    """

    async def _has_read(self, group_identifier):
        # `model` is a relation to the model registry, not a string, so the name is compared
        # after fetching rather than filtered on.
        access = await get_model("ModelAccess").filter(read_perm=True).all()
        for entry in access:
            await entry.fetch_related("model", "group")
            if not entry.model or entry.model.model != "WebsiteDomain":
                continue
            if entry.group and entry.group.identifier == group_identifier:
                return True
        return False

    async def test_the_public_group_is_not_granted_read(self):
        self.assertFalse(
            await self._has_read("core_public"),
            "public read on WebsiteDomain lets any visitor enumerate every site's hostnames",
        )

    async def test_the_portal_group_is_not_granted_read(self):
        self.assertFalse(await self._has_read("core_portal"))

    async def test_resolution_still_works_without_the_grant(self):
        """The reason the grant can be absent — so if this breaks, the grant is not the fix."""
        company = await self._first_company()
        site = await self._site("Ungranted Site", "ungranted.example.com", company)
        await get_model("WebsiteDomain").create(
            website=site.id, host="ungranted-alias.example.com", redirect_to_canonical=False
        )

        async with self.act_as_role("core_public"):
            resolved = await get_model("Website").for_host("ungranted-alias.example.com")
            self.assertIsNotNone(resolved, "an alias stopped resolving for an anonymous visitor")
            self.assertEqual(resolved.id, site.id)
            self.assertTrue(
                await resolved.alias_serves_in_place("ungranted-alias.example.com"),
                "the alias's redirect preference was unreadable, so it silently defaulted",
            )


class TestUnmatchedHosts(_RoutingCase):
    async def test_the_only_site_serves_any_host(self):
        """A fresh install ships one site with no domain and must answer on localhost,
        on a staging URL and on the real domain long before that field is filled in."""
        Website = get_model("Website")
        sites = await Website.filter(active__eq=True).all()
        # Park every site but one, so this asserts about a genuinely single-site install.
        keep = sites[0]
        for site in sites[1:]:
            await site.update(active=False)
        try:
            resolved = await self._controller()._fallback_website("nobody.example.com")
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved.id, keep.id)
        finally:
            for site in sites[1:]:
                await site.update(active=True)

    async def test_with_several_sites_an_unknown_host_lands_on_the_default(self):
        company = await self._first_company()
        await self._site("Fallback Extra", "fallback-extra.example.com", company)
        default = await get_model("Website").filter(
            is_default__eq=True, active__eq=True
        ).first()
        if not default:
            self.skipTest("no default website in the fixture set")

        resolved = await self._controller()._fallback_website("unknown.example.com")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.id, default.id)


class TestExactlyOneDefaultPerCompany(_RoutingCase):
    """The flag decides which site an unmatched host lands on, so it cannot be ambiguous.

    Nothing used to enforce it: two sites could both claim it and `filter(is_default=True)
    .first()` picked whichever row came back, while zero claimants fell through to "the
    first active website" — the same arbitrariness one step further down.
    """

    async def _reread(self, site):
        """The row as the database now holds it.

        Explicit re-reads, because the assertion is about what was WRITTEN: an in-memory
        record still carrying the value it was created with would pass these tests without
        the settling pass existing at all.
        """
        return await get_model("Website").filter(id=site.id).first()

    async def _defaults_for(self, company):
        return await get_model("Website").filter(
            company__id__eq=company.id, is_default__eq=True, active__eq=True
        ).all()

    async def test_the_first_site_of_a_company_becomes_its_default(self):
        company = await self._company("Default Co First")
        site = await self._site("Only Site", "default-first.example.com", company)

        stored = await self._reread(site)
        self.assertTrue(stored.is_default, "a company's only site was left with no default")

    async def test_a_new_default_unticks_the_previous_one(self):
        company = await self._company("Default Co Swap")
        first = await self._site("Swap One", "swap-one.example.com", company)
        second = await self._site("Swap Two", "swap-two.example.com", company)

        await second.update(is_default=True)

        defaults = await self._defaults_for(company)
        self.assertEqual(
            [d.id for d in defaults], [second.id],
            "ticking a new default left the company with more than one",
        )
        self.assertFalse((await self._reread(first)).is_default)

    async def test_archiving_the_default_promotes_another(self):
        company = await self._company("Default Co Archive")
        first = await self._site("Archive One", "arch-one.example.com", company)
        second = await self._site("Archive Two", "arch-two.example.com", company)
        self.assertTrue(
            (await self._reread(first)).is_default,
            "the first site should have been the company's default before it was archived",
        )

        await first.update(active=False)

        defaults = await self._defaults_for(company)
        self.assertEqual(
            [d.id for d in defaults], [second.id],
            "archiving the default left the company with none",
        )

    async def test_two_companies_each_keep_their_own_default(self):
        """The flag is per company, so settling one must not disturb the other."""
        company_a = await self._company("Default Co A")
        company_b = await self._company("Default Co B")
        site_a = await self._site("Per Co A", "perco-a.example.com", company_a)
        site_b = await self._site("Per Co B", "perco-b.example.com", company_b)

        self.assertEqual([d.id for d in await self._defaults_for(company_a)], [site_a.id])
        self.assertEqual([d.id for d in await self._defaults_for(company_b)], [site_b.id])

    async def test_an_unmatched_host_resolves_the_same_way_every_time(self):
        """Several companies each have a default, and the host names none of them. The
        answer must not depend on row order."""
        company = await self._company("Deterministic Co")
        await self._site("Deterministic One", "det-one.example.com", company)
        await self._site("Deterministic Two", "det-two.example.com", company)

        controller = self._controller()
        first = await controller._fallback_website("nothing.example.com")
        second = await controller._fallback_website("nothing.example.com")
        self.assertIsNotNone(first)
        self.assertEqual(first.id, second.id)


class TestANewSiteIsUsable(_RoutingCase):
    """A Website record used to be the only thing `create` made.

    No home page, no navigation, `homepage` and `default_menu` both blank — so the new
    site's domain redirected to /app, the builder had nothing to open, and the only clue
    was that nothing happened. The install's first site hid it, because its content comes
    from a data file.
    """

    async def test_a_new_site_gets_a_home_page(self):
        company = await self._first_company()
        site = await self._site("Starter Site", "starter.example.com", company)

        home = await get_model("WebPage").filter(
            website__id__eq=site.id, slug__eq=""
        ).first()
        self.assertIsNotNone(home, "a new site was created with no home page")
        self.assertTrue(home.published, "the home page was created unpublished")

    async def test_a_new_site_gets_a_navigation_menu(self):
        company = await self._first_company()
        site = await self._site("Starter Nav Site", "starter-nav.example.com", company)

        menu = await get_model("WebsiteMenu").filter(website__id__eq=site.id).first()
        self.assertIsNotNone(menu, "a new site was created with no navigation menu")
        items = await get_model("WebsiteMenuItem").filter(menu__id__eq=menu.id).all()
        self.assertTrue(items, "the navigation menu was created with no items")

    async def test_a_new_site_points_at_what_was_built(self):
        """Leaving the fields blank means every request re-derives the home page by slug."""
        company = await self._first_company()
        site = await self._site("Starter Wired Site", "starter-wired.example.com", company)

        stored = await get_model("Website").filter(id=site.id).first()
        self.assertIsNotNone(stored.homepage_id, "the site was not pointed at its home page")
        self.assertIsNotNone(stored.default_menu_id, "the site was not pointed at its menu")

    async def test_two_new_sites_do_not_collide(self):
        """Both want the empty slug and a menu identifier; neither is allowed to fail."""
        company = await self._first_company()
        first = await self._site("Collide One", "collide-one.example.com", company)
        second = await self._site("Collide Two", "collide-two.example.com", company)

        WebPage = get_model("WebPage")
        self.assertIsNotNone(await WebPage.filter(website__id__eq=first.id, slug__eq="").first())
        self.assertIsNotNone(await WebPage.filter(website__id__eq=second.id, slug__eq="").first())

    async def test_provisioning_again_changes_nothing(self):
        """It is the repair path as well as the creation path, so it must be idempotent."""
        company = await self._first_company()
        site = await self._site("Idempotent Site", "idempotent.example.com", company)

        WebPage = get_model("WebPage")
        before = len(await WebPage.filter(website__id__eq=site.id).all())
        await site.provision_starter_content()
        after = len(await WebPage.filter(website__id__eq=site.id).all())
        self.assertEqual(before, after, "provisioning twice created a second home page")

    async def test_a_new_site_matches_the_seeded_one(self):
        """The seed file and this hook are two producers of one shape, which is the
        arrangement that drifts. Nothing detects that for us, so it is pinned here."""
        company = await self._first_company()
        seeded = await get_model("Website").filter(is_default__eq=True).first()
        if not seeded:
            self.skipTest("no seeded default website in the fixture set")
        fresh = await self._site("Parity Site", "parity.example.com", company)

        WebPage = get_model("WebPage")
        WebsiteMenu = get_model("WebsiteMenu")
        for site, label in ((seeded, "the seeded site"), (fresh, "a newly created site")):
            home = await WebPage.filter(website__id__eq=site.id, slug__eq="").first()
            self.assertIsNotNone(home, f"{label} has no home page")
            self.assertTrue(home.published, f"{label}'s home page is unpublished")
            menu = await WebsiteMenu.filter(website__id__eq=site.id).first()
            self.assertIsNotNone(menu, f"{label} has no navigation menu")
            items = await get_model("WebsiteMenuItem").filter(menu__id__eq=menu.id).all()
            self.assertTrue(items, f"{label}'s navigation menu is empty")


class TestPagesDoNotCrossSites(_RoutingCase):
    async def test_a_page_is_not_served_from_another_site(self):
        """The catch-all used to fall back to "any page with this slug", so one site's
        /about was served to a visitor of another whenever no site resolved."""
        company = await self._first_company()
        site_a = await self._site("Page Site A", "page-a.example.com", company)
        site_b = await self._site("Page Site B", "page-b.example.com", company)

        await get_model("WebPage").create(
            name="About A", slug="about-crosscheck", website=site_a.id, published=True
        )

        controller = self._controller()
        request = _Req(host="page-b.example.com", path="/about-crosscheck")
        controller._current_request = request
        page = await controller._get_page("about-crosscheck")

        self.assertIsNone(
            page, "site B was served site A's page because no page of its own matched"
        )
        # And site A still gets its own.
        controller_a = self._controller()
        controller_a._current_request = _Req(host="page-a.example.com", path="/about-crosscheck")
        self.assertIsNotNone(await controller_a._get_page("about-crosscheck"))

    async def test_the_same_slug_may_exist_on_both_sites(self):
        company = await self._first_company()
        site_a = await self._site("Slug Site A", "slug-a.example.com", company)
        site_b = await self._site("Slug Site B", "slug-b.example.com", company)

        WebPage = get_model("WebPage")
        page_a = (await WebPage.create(
            name="Contact A", slug="contact-crosscheck", website=site_a.id, published=True
        ))[0]
        page_b = (await WebPage.create(
            name="Contact B", slug="contact-crosscheck", website=site_b.id, published=True
        ))[0]

        controller = self._controller()
        controller._current_request = _Req(host="slug-b.example.com", path="/contact-crosscheck")
        served = await controller._get_page("contact-crosscheck")
        self.assertIsNotNone(served)
        self.assertEqual(served.id, page_b.id, "site B was served site A's page")
        self.assertNotEqual(served.id, page_a.id)
