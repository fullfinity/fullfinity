# SPDX-License-Identifier: Apache-2.0
"""Composing a page's chrome must not require the VISITOR to hold read on the site's config.

Reported from production, on `/book` and on `/events`, as a 500 with a stack trace:

    You are not allowed to perform read operations on model WebsiteTemplatePage.

The website's own catch-all never had this, because `render_page` wraps its whole render in
`elevate()`. But every app that serves a public page from its OWN route — the shop, checkout,
the blog, events, courses, appointments, surveys, payment pages — calls
`_build_render_context` directly, and got no such wrapper. So the chrome builder read the
template-page registry, the theme and the site's languages with the visitor's rights, and an
anonymous visitor (or a customer holding only portal access) holds read on none of it.

The whole class was invisible to the suite: every test runs inside an ambient `elevate()`, so
a permission failure on a public page cannot reproduce there. Hence `act_as_role`, which
turns that elevation off for the block — the only way this test can fail when the fix is
removed.

Run: ./fullfinity-server -c config.yaml test --module website -k public_render_needs_no_acl
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, path="/book"):
        self.query_params = {}
        self.cookies = {}
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()


class TestAVisitorCanHaveAPageComposedForThem(TestCase):
    """The chrome builder, run as the two audiences that hold no configuration access."""

    def _controller(self):
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    # The two audiences that browse a website: an anonymous visitor (`core_public`, the group
    # the framework's own guest identity carries) and a signed-in customer (`core_portal`).
    VISITORS = ("core_public", "core_portal")

    async def _visitor(self, group):
        """An email whose user holds ONLY `group` — which takes deliberate work.

        `act_as_role("core_public")` on its own is not a visitor: when it does not find a user
        it MINTS one, and a minted user inherits the Default User Template's groups, which
        include `core_internal` — the group that already holds every grant under test here.
        Pointing it at the seeded `guest` user does not help either: that record is archived,
        so the plain `filter()` inside `act_as_role` misses it and mints the same internal
        user under that address. Both spellings passed with every fix reverted.

        Passing `groups` to `create` is what avoids it: a relational value supplied by the
        caller skips the field's default, so this user holds exactly the one group.
        """
        User, Group = get_model("User"), get_model("Group")
        email = f"visitor_{group}@test.fullfinity"
        if not await User.filter(email__eq=email).first():
            record = await Group.filter(identifier__eq=group).first()
            self.assertIsNotNone(record, f"{group} group is missing")
            await User.create(
                name=f"Visitor ({group})",
                email=email,
                state="Activated",
                groups=[["link", record.id]],
            )
        user = await User.filter(email__eq=email).first()
        await user.fetch_related("groups")
        self.assertEqual(
            sorted(g.identifier for g in (user.groups or [])),
            [group],
            "the fixture visitor picked up another group — with core_internal among them "
            "this whole test class passes no matter what the grants say",
        )
        return email

    async def _compose_as(self, group):
        """Build a render context for a route-backed page, with ACL enforced."""
        controller = self._controller()
        request = _Req()
        controller._current_request = request
        page = controller._create_dynamic_page(
            name="Book an Appointment",
            website=await get_model("Website").filter(is_default=True).first(),
        )
        request_context = await controller._get_request_context(request, "book")

        async with self.act_as_role(group, email=await self._visitor(group)):
            return await controller._build_render_context(page, [], request_context)

    async def test_every_public_identity_gets_their_page_composed(self):
        for group in self.VISITORS:
            context = await self._compose_as(group)

            self.assertIsInstance(
                context,
                dict,
                f"an app's own public page (/book, /events, the shop, a blog post) could not "
                f"be composed for the {group} identity — the reported 500",
            )

    async def test_the_chrome_models_are_readable_by_a_visitor(self):
        """The grants themselves, at a visitor's own rights — no elevation anywhere near.

        `WebsiteTemplatePage` is the model from the reported traceback; `Language` is what the
        same composition reaches a few lines later, and it was missing the same pair. Both are
        read through their own public entry points, so this fails if either grant is dropped.
        """
        for group in self.VISITORS:
            async with self.act_as_role(group, email=await self._visitor(group)):
                # Whether a record matches is not the point — that it can be ASKED is.
                await get_model("WebsiteTemplatePage").for_route("/book")
                languages = await get_model("Language").filter(active=True).all()

            self.assertIsNotNone(
                languages, f"the site's languages could not be read by {group}"
            )
