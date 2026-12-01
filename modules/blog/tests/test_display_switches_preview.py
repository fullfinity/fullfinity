# SPDX-License-Identifier: Apache-2.0
"""The blog's display switches move the builder's preview before they are saved.

Reported: turning "Comments" off in the page builder left the preview showing the comment
thread. The switches are `pageBuilderPanel` fields on `Website`, and the blog route reads
them off the record it resolves for the request — so what they need is for that record to
carry the builder's unsaved edit. It does now (`_apply_website_draft`), which is why this
test lives at the resolver rather than in the template: no blog code was involved in the
bug and none is involved in the fix.

Run: ./fullfinity-server -c config.yaml test --module blog -k display_switches_preview
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, **params):
        self.query_params = params
        self.headers = {}


class TestBlogDisplaySwitchesPreview(TestCase):
    async def test_an_unsaved_switch_is_what_the_post_renders_with(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        Website = get_model("Website")
        site = await Website.filter(is_default__eq=True).first() or await Website.filter().first()
        if not site:
            self.skipTest("no website is installed")
        await site.update(blog_show_comments=True)

        try:
            stored = await Website.store_preview_draft(
                {"_website": {"blog_show_comments": False}}
            )
        except Exception:
            self.skipTest("cache backend not available")
        token = (stored or {}).get("token")
        if not token:
            self.skipTest("cache backend not available")

        controller = WebControllerWebsite()

        # The draft overlay is granted to whoever edits the site; the caller is stated here.
        async def _groups():
            return ["website_admin"]

        controller._group_names = _groups
        website = await controller._get_website_for_request(
            _Req(preview="1", preview_token=token, website=site.identifier)
        )

        self.assertFalse(
            website.blog_show_comments,
            "the blog route would read the SAVED switch, so turning Comments off in the "
            "builder leaves the preview showing the comment thread",
        )
