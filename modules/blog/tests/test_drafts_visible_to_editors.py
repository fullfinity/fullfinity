# SPDX-License-Identifier: Apache-2.0
"""A draft post is visible to whoever edits the site, and hidden from everyone else.

Reported: signed in as admin, the blog showed no draft posts — an author could not read their
own unfinished post on the site it belongs to unless they knew to append `?preview=1`. The
website already answers this for an unpublished PAGE (an editor sees it, a visitor gets 404),
so the same Published switch was giving two different answers depending on whether the thing
behind the URL was a page or a post.

The half that makes it safe is the label: every surface that shows a draft marks it as one,
so "visible to me" is never mistaken for "live".

Run: ./fullfinity-server -c config.yaml test --module blog -k drafts_visible_to_editors
"""

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.blog.routes.blog import LISTED_STATUSES, fetch_related_posts


class _Req:
    def __init__(self, path, **params):
        self.query_params = params
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()


class _BlogControllerFixture(TestCase):
    """The blog's routes and the website's gates compose into ONE controller at runtime.

    `_drafts_visible` is declared in the blog module and calls `_may_see_unpublished`, declared
    in the website module; neither class has both halves on its own, so the test has to ask for
    the composed class the request path uses rather than instantiating either one.
    """

    def _controller(self, groups=("core_portal",)):
        from fullfinity.engine.controller import compose_controllers_for_db
        from fullfinity.engine.module_registry import get_installed_modules

        db = env_ctx.get().db_name
        composed = compose_controllers_for_db(db, set(get_installed_modules(db) or [])).get("web")
        if composed is None or not hasattr(composed, "_drafts_visible"):
            # The harness does not always hand back a registry carrying this database's
            # extensions. The composition is not what is under test here, so build the same
            # MRO a request gets — through the metaclass, the way composition builds it.
            from fullfinity.modules.blog.routes.blog import BlogControllerWebsite
            from fullfinity.modules.core.routes.web import WebController
            from fullfinity.modules.website.routes.web_website import WebControllerWebsite

            composed = type(
                "ComposedWebForTest", (BlogControllerWebsite, WebControllerWebsite, WebController), {}
            )
        controller = composed()

        async def _groups():
            return list(groups)

        # Visitor and editor are told apart by group, and every user the harness mints lands in
        # the same one — so the caller is stated here, which is the input the decision reads.
        controller._group_names = _groups
        return controller

    async def _website(self):
        site = await get_model("Website").filter().first()
        if not site:
            self.skipTest("no website fixture")
        return site

    async def _post(self, slug, status):
        return (
            await get_model("BlogPost").create(
                title=f"Draft Gate {slug}", slug=slug, website=await self._website(), status=status
            )
        )[0]


class TestWhoSeesADraft(_BlogControllerFixture):
    async def test_an_editor_sees_drafts(self):
        self.assertTrue(await self._controller(groups=["website_admin"])._drafts_visible())

    async def test_a_website_user_does_too(self):
        """The three groups that may read an unpublished page, not website_admin alone."""
        self.assertTrue(await self._controller(groups=["website_user"])._drafts_visible())

    async def test_a_visitor_does_not(self):
        self.assertFalse(await self._controller()._drafts_visible())

    async def test_an_anonymous_request_does_not(self):
        self.assertFalse(await self._controller(groups=[])._drafts_visible())

    async def test_preview_still_works_on_its_own(self):
        controller = self._controller()
        controller._preview_mode = True

        self.assertTrue(await controller._drafts_visible())


class TestARetiredPostStaysOutOfListings(_BlogControllerFixture):
    """Draft and Archived are not the same request.

    A draft is work in progress and belongs in the list its author is working through. An
    archived post was deliberately retired, and a site that puts every retirement back into the
    editor's listing buries the live blog under content nobody meant to show again — so the
    listing leaves it out while its own URL still opens.
    """

    async def test_a_listing_carries_drafts(self):
        self.assertIn("Draft", LISTED_STATUSES)

    async def test_a_listing_leaves_archived_out(self):
        self.assertNotIn("Archived", LISTED_STATUSES)

    async def test_the_public_half_is_unchanged(self):
        self.assertIn("Published", LISTED_STATUSES)


class TestRelatedPostsFollowTheReader(_BlogControllerFixture):
    async def _category(self):
        return (await get_model("BlogCategory").create(name="Draft Gate Cat", slug="draft-gate-cat"))[0]

    async def _pair(self, prefix):
        """One published post to read, one draft in the same category to be related to it."""
        site = await self._website()
        category = await self._category()
        BlogPost = get_model("BlogPost")
        read = (
            await BlogPost.create(
                title=f"{prefix} read", slug=f"{prefix}-read", website=site,
                category=category, status="Published",
            )
        )[0]
        await BlogPost.create(
            title=f"{prefix} draft", slug=f"{prefix}-draft", website=site,
            category=category, status="Draft",
        )
        return site, read

    async def test_a_visitor_gets_only_published_related_posts(self):
        site, read = await self._pair("rel-visitor")

        related = await fetch_related_posts(read, site.id)

        self.assertEqual(
            [p.status for p in related],
            ["Published"] * len(related),
            "a draft leaked into the related-posts rail of a public page",
        )

    async def test_an_editor_gets_the_draft_too(self):
        site, read = await self._pair("rel-editor")

        related = await fetch_related_posts(read, site.id, include_drafts=True)

        self.assertIn(
            "Draft",
            [p.status for p in related],
            "the editor's own draft was missing from the rail under a post in its category",
        )


class TestEveryReadingSurfaceAsks(TestCase):
    """The listing and the single post must both consult the gate, or the switch splits again.

    Driving those two through a real render needs the whole request stack, so what is pinned
    here is that neither read goes back to a hardcoded status filter — which is precisely how
    the blog and the website came to disagree in the first place.
    """

    def _source(self, name):
        import inspect

        from fullfinity.modules.blog.routes.blog import BlogControllerWebsite

        return inspect.getsource(getattr(BlogControllerWebsite, name))

    async def test_the_listing_asks(self):
        self.assertIn("_drafts_visible()", self._source("_render_blog_list"))

    async def test_the_single_post_asks(self):
        self.assertIn("_drafts_visible()", self._source("_render_blog_post"))

    async def test_a_draft_is_not_counted_as_a_view(self):
        """The number is shown to the author as "people who read this", so an author opening
        their own unpublished draft must not appear in it."""
        self.assertIn('post.status == "Published"', self._source("_render_blog_post"))


class TestMachineSurfacesStayPublic(_BlogControllerFixture):
    """The feed and the sitemap are read by strangers and search engines, never by an editor
    browsing — so nothing about who is signed in may change them. A draft in the sitemap asks
    Google to index a page it will be served a 404 for."""

    async def test_the_sitemap_omits_a_draft(self):
        site = await self._website()
        await self._post("sitemap-draft-gate", "Draft")

        urls = await self._controller(groups=["website_admin"]).collect_content_sitemap_urls(
            site, "https://example.com"
        )

        self.assertNotIn(
            "https://example.com/blog/sitemap-draft-gate",
            [u for u, _ in urls],
        )

    async def test_the_sitemap_still_lists_a_published_post(self):
        site = await self._website()
        await self._post("sitemap-live-gate", "Published")

        urls = await self._controller(groups=["website_admin"]).collect_content_sitemap_urls(
            site, "https://example.com"
        )

        self.assertIn("https://example.com/blog/sitemap-live-gate", [u for u, _ in urls])
