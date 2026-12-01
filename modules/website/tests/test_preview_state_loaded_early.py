# SPDX-License-Identifier: Apache-2.0
"""The page builder's live preview reaches every chromed page, including ones we never wrote.

A draft carries four things — the theme (`_theme`), the brand (`_brand`), the chrome
templates (`_header*`/`_footer*`) and per-section settings — and the first three are
consumed while the render context is built. That made *when* a route loaded the draft
decide how much of the preview worked:

    load before the context is built  ->  theme + brand + chrome + sections
    load after                        ->  sections only
    never load                        ->  nothing

Blog posts never loaded it; the storefront loaded it after its context was built. Both read
as working — sections updated on the product page — while changing a colour or a header
style silently rendered the saved site. Nothing raised.

The fix is that the overlay is no longer something a route opts into: `_build_render_context`
loads it. So a module that adds its own server-rendered pages — a forum, a directory, a jobs
board — gets live preview by rendering on this chrome, and cannot get the ordering wrong.
What stays opt-in is `_preview_mode`, which relaxes publication checks; that one is a
content-visibility decision, and a public surface must not inherit it by accident.

The structural checks are source-level because that is where the invariant lives — a call
site and an ordering, not a value.
"""

import ast
import os

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_WEB_WEBSITE = "modules/website/routes/web_website.py"

# Routes that serve records edited in the builder, and so must also opt into showing the
# unpublished ones. The overlay needs no list — it is automatic.
_UNPUBLISHED_CONTENT_RENDERERS = [
    (_WEB_WEBSITE, "render_page"),
    ("modules/blog/routes/blog.py", "_render_blog_list"),
    ("modules/blog/routes/blog.py", "_render_blog_post"),
    ("modules/ecommerce/routes/shop.py", "_render_shop_catalog"),
    ("modules/ecommerce/routes/shop.py", "_render_shop_product"),
]


def _find_method(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name:
            return node
    return None


def _self_call_lines(node, attr):
    """Line numbers of every `self.<attr>(...)` call inside `node`."""
    lines = []
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == attr
            and isinstance(func.value, ast.Name)
            and func.value.id == "self"
        ):
            lines.append(child.lineno)
    return sorted(lines)


class _SourceCase(TestCase):
    def _method(self, rel_path, name):
        path = os.path.join(_ROOT, rel_path)
        if not os.path.exists(path):
            self.skipTest(f"{rel_path} not present in this install")
        with open(path) as fh:
            tree = ast.parse(fh.read(), filename=path)
        node = _find_method(tree, name)
        self.assertIsNotNone(node, f"{rel_path} no longer defines {name}()")
        return node


class TestTheOverlayIsAutomatic(_SourceCase):
    """The guarantee a third-party page depends on without knowing it exists."""

    def test_build_render_context_loads_the_draft(self):
        node = self._method(_WEB_WEBSITE, "_build_render_context")
        loaded = _self_call_lines(node, "_load_preview_draft")

        self.assertTrue(
            loaded,
            "_build_render_context no longer loads the preview draft, so live preview is "
            "opt-in again. Every page whose route doesn't happen to load it — including "
            "pages from modules that know nothing about the builder — will render the "
            "SAVED theme, brand and chrome while the builder shows edits, with no error.",
        )

    def test_the_draft_is_loaded_before_the_context_is_built(self):
        """Inside the method, the load must precede the super() call that consumes it."""
        node = self._method(_WEB_WEBSITE, "_build_render_context")
        loaded = _self_call_lines(node, "_load_preview_draft")
        built = [
            child.lineno
            for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "_build_render_context"
        ]
        self.assertTrue(built, "_build_render_context no longer delegates to super()")
        self.assertLess(
            loaded[0],
            built[0],
            "the draft is loaded after the context is built, so the theme, brand and "
            "chrome resolve from the SAVED site while the sections below them render "
            "EDITED — a half-applied preview that raises nothing.",
        )


class TestUnpublishedContentIsOptedIntoDeliberately(_SourceCase):
    """Routes serving builder-edited records still ask for `_preview_mode` themselves."""

    def test_each_renderer_calls_load_preview_state(self):
        offenders = [
            f"{rel}::{name}()"
            for rel, name in _UNPUBLISHED_CONTENT_RENDERERS
            if not _self_call_lines(self._method(rel, name), "_load_preview_state")
        ]
        self.assertEqual(
            offenders,
            [],
            "these routes serve records the builder edits, but never call "
            "self._load_preview_state(request) — previewing an unpublished page or a "
            "draft post from the builder will 404: " + ", ".join(offenders),
        )

    def test_preview_mode_is_set_before_the_records_are_queried(self):
        """`_preview_mode` gates the content query, which runs before the context build."""
        offenders = []
        for rel, name in _UNPUBLISHED_CONTENT_RENDERERS:
            node = self._method(rel, name)
            built = _self_call_lines(node, "_build_render_context")
            loaded = _self_call_lines(node, "_load_preview_state")
            if built and loaded and loaded[0] > built[0]:
                offenders.append(f"{rel}::{name}()")
        self.assertEqual(
            offenders,
            [],
            "these routes ask for preview mode after building their render context — too "
            "late for the query that decides whether an unpublished record is visible: "
            + ", ".join(offenders),
        )


class TestPreviewLoaderContract(TestCase):
    """The two halves are genuinely separate, and neither survives into the next request."""

    def _controller(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        controller = WebControllerWebsite()

        # Preview shows what the public may not see, so it is granted to whoever edits the
        # site. Every user the harness mints holds the same groups, so the caller is stated
        # here — these tests are about WHAT the two loaders do, not about who may call them
        # (that is pinned in test_unpublished_pages_stay_hidden).
        async def _groups():
            return ["website_admin"]

        controller._group_names = _groups
        return controller

    class _Req:
        def __init__(self, **params):
            self.query_params = params

    async def _token(self):
        Website = get_model("Website")
        try:
            stored = await Website.store_preview_draft({"_theme": {"primary": "#abcdef"}})
        except Exception:
            self.skipTest("cache backend not available")
        if not stored or not stored.get("token"):
            self.skipTest("cache backend not available")
        return stored["token"]

    async def test_a_plain_request_carries_no_draft(self):
        controller = self._controller()
        await controller._load_preview_draft(self._Req())

        self.assertIsNone(controller._draft_settings)
        self.assertFalse(controller._preview_mode)

    async def test_the_overlay_alone_does_not_unlock_unpublished_records(self):
        """A chromed public page picks up drafted styling without becoming a way to read
        what hasn't been published."""
        controller = self._controller()
        await controller._load_preview_draft(
            self._Req(preview="1", preview_token=await self._token())
        )

        self.assertEqual(
            (controller._draft_settings or {}).get("_theme"), {"primary": "#abcdef"}
        )
        self.assertFalse(
            controller._preview_mode,
            "loading the presentation overlay also opened the route's unpublished "
            "records — that decision belongs to the route, not to the chrome",
        )

    async def test_load_preview_state_adds_preview_mode(self):
        controller = self._controller()
        await controller._load_preview_state(
            self._Req(preview="1", preview_token=await self._token())
        )

        self.assertTrue(controller._preview_mode)
        self.assertEqual(
            (controller._draft_settings or {}).get("_theme"), {"primary": "#abcdef"}
        )

    def _visitor_controller(self):
        """A caller who does not edit the site — a public visitor, a portal contact."""
        controller = self._controller()

        async def _groups():
            return []

        controller._group_names = _groups
        return controller

    async def test_a_visitor_cannot_overlay_a_draft_onto_the_live_site(self):
        """The overlay replaces what the page renders, and section templates print settings
        as markup — honoured for anyone, a link on the customer's own domain carried
        attacker-chosen HTML and script to whoever opened it."""
        controller = self._visitor_controller()
        await controller._load_preview_draft(
            self._Req(
                preview="1",
                preview_token=await self._token(),
                preview_theme="website_obsidian_theme",
            )
        )

        self.assertIsNone(
            controller._draft_settings,
            "a visitor who does not edit the site had a draft overlaid onto the page",
        )
        self.assertIsNone(controller._preview_theme_module_id)
        self.assertFalse(controller._preview_mode)

    async def test_a_draft_carried_in_the_url_is_not_read(self):
        """Only a server-stored draft is applied: content written entirely by whoever
        composed the link is ignored, even for an editor following it."""
        import base64
        import json

        draft = base64.b64encode(
            json.dumps({"_theme": {"primary": "#000000"}}).encode()
        ).decode()
        controller = self._controller()
        await controller._load_preview_draft(self._Req(preview="1", draft=draft))

        self.assertIsNone(controller._draft_settings)

    async def test_a_new_request_clears_the_previous_one(self):
        """Controllers are reused across requests — neither a stale draft nor a stale
        preview flag may reach the next visitor."""
        controller = self._controller()
        await controller._load_preview_state(
            self._Req(preview="1", preview_token=await self._token())
        )
        self.assertIsNotNone(controller._draft_settings)
        self.assertTrue(controller._preview_mode)

        await controller._load_preview_draft(self._Req())

        self.assertIsNone(
            controller._draft_settings,
            "a draft from a preview request survived into an ordinary one — the next "
            "visitor would be served someone else's unsaved edits",
        )
        self.assertFalse(
            controller._preview_mode,
            "preview mode survived into an ordinary request — unpublished records would "
            "be served to the public",
        )
