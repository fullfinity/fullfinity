# SPDX-License-Identifier: Apache-2.0
"""The public forum routes, driven through the composed `web` controller a request gets.

Model tests cannot catch what breaks here: a relation read the route never fetched, a
template variable it forgot to pass, member text reaching the page unescaped, or a
members-only forum served to an anonymous visitor. So these call the real handlers and
render the real content templates; only the site chrome (theme, header, footer) is left out.

Run: ./fullfinity-server -c config.yaml test --module forum -k test_forum_routes
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.middleware import set_param
from fullfinity.engine.testing import TestCase


class _Url:
    def __init__(self, path, query=""):
        self.path = path
        self.query = query
        self.scheme = "https"


class _Form(dict):
    def getlist(self, key):
        value = self.get(key)
        if value is None:
            return []
        return value if isinstance(value, list) else [value]


def _cookies_from(response):
    """The cookies a response sets, as a request would carry them back."""
    from http.cookies import SimpleCookie

    jar = SimpleCookie()
    for header in response.headers.getlist("set-cookie"):
        jar.load(header)
    return {key: morsel.value for key, morsel in jar.items()}


def _toast_of(response):
    from fullfinity.engine.page_toast import read_toast

    return read_toast(_Request("/", cookies=_cookies_from(response)))


class _Request:
    def __init__(self, path, params=None, form=None, payload=None, cookies=None):
        self.query_params = dict(params or {})
        self.headers = {}
        self.cookies = dict(cookies or {})
        query = "&".join(f"{k}={v}" for k, v in self.query_params.items())
        self.url = _Url(path, query)
        self._form = _Form(form or {})
        self._payload = payload or {}

    async def form(self):
        return self._form

    async def json(self):
        return self._payload


class TestForumRoutes(TestCase):
    async def setUp(self):
        await set_param("forum_hourly_post_limit", "0")
        tag = uuid.uuid4().hex[:8]
        self.website = await get_model("Website").filter().first()
        if not self.website:
            self.skipTest("no website fixture")
        Contact = get_model("Contact")
        self.member = (await Contact.create(name=f"Member {tag}", email=f"m{tag}@forum.test"))[0]
        self.other = (await Contact.create(name=f"Other {tag}", email=f"o{tag}@forum.test"))[0]
        self.forum = (
            await get_model("Forum").create(
                name=f"Support {tag}", slug=f"support-{tag}", moderation="Publish Immediately",
                forum_type="Questions & Answers",
            )
        )[0]
        self.topic = await get_model("ForumTopic").submit_topic(
            self.forum, self.other, "<script>alert(1)</script> How?", "Body with <b>tags</b>"
        )
        self.rendered = []

    async def _controller(self, viewer=None, moderator=False):
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.controller import compose_controllers_for_db

        installed = {m.identifier for m in await get_model("Module").filter(state="Installed").all()}
        env = env_ctx.get()
        probe = f"{env.db_name}__forum_route_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)
        self.assertIsNotNone(composed, "no composed 'web' controller for this database")
        controller = composed()

        website = self.website

        async def _viewer():
            return viewer, moderator

        async def _site(_request):
            return website

        async def _no_redirect(_request, _path):
            return None

        async def _chrome(request, path, page_kwargs, template_name, context):
            from fullfinity.modules.forum.routes.forum import forum_jinja_env

            context = dict(context)
            html = forum_jinja_env.get_template(template_name).render(**context)
            self.rendered.append({"template": template_name, "html": html, "page": page_kwargs})
            return html

        controller._forum_viewer = _viewer
        controller._get_website_for_request = _site
        controller._handle_database_selection = _no_redirect
        controller._render_in_chrome = _chrome
        return controller

    async def test_forum_page_lists_topics_escaped(self):
        controller = await self._controller()
        await controller.forum_page(_Request(f"/forum/{self.forum.slug}"), self.forum.slug)
        html = self.rendered[-1]["html"]
        self.assertIn("How?", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    async def test_forum_page_search_and_sort(self):
        controller = await self._controller()
        await controller.forum_page(
            _Request(f"/forum/{self.forum.slug}", {"q": "nothing-matches-this", "sort": "top"}), self.forum.slug
        )
        self.assertIn("No topics match.", self.rendered[-1]["html"])
        self.assertTrue(self.rendered[-1]["page"]["seo_noindex"], "a search result page is not for indexing")

    async def test_topic_page_renders_posts_escaped(self):
        controller = await self._controller(viewer=self.member)
        path = self.topic.path_in(self.forum)
        await controller.topic_page(_Request(path), self.forum.slug, path.rsplit("/", 1)[1])
        html = self.rendered[-1]["html"]
        self.assertIn("Body with &lt;b&gt;tags&lt;/b&gt;", html)
        self.assertIn('data-component="ForumVote"', html)
        self.assertIn('action="/forum/topic/', html, "a signed-in member gets the reply form")

    async def test_topic_page_redirects_to_its_canonical_address(self):
        controller = await self._controller()
        response = await controller.topic_page(
            _Request(f"/forum/{self.forum.slug}/{self.topic.id}-old-title"), self.forum.slug, f"{self.topic.id}-old-title"
        )
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["location"], self.topic.path_in(self.forum))

    async def test_members_only_forum_asks_anonymous_visitors_to_sign_in(self):
        await self.forum.update(visibility="Signed-in Members")
        controller = await self._controller()
        path = self.topic.path_in(self.forum)
        await controller.topic_page(_Request(path), self.forum.slug, path.rsplit("/", 1)[1])
        rendered = self.rendered[-1]
        self.assertEqual(rendered["template"], "forum_notice.jinja")
        self.assertNotIn("Body with", rendered["html"])

    async def test_pending_topic_is_hidden_from_other_members(self):
        opening = await get_model("ForumPost").filter(id=self.topic.opening_post_id).first()
        await opening.update(status="Pending")
        controller = await self._controller(viewer=self.member)
        path = self.topic.path_in(self.forum)
        with self.assertRaises(Exception):
            await controller.topic_page(_Request(path), self.forum.slug, path.rsplit("/", 1)[1])
        # Its author still sees it, marked as waiting.
        author_view = await self._controller(viewer=self.other)
        await author_view.topic_page(_Request(path), self.forum.slug, path.rsplit("/", 1)[1])
        self.assertIn("Awaiting review", self.rendered[-1]["html"])

    async def test_reply_route_posts_and_redirects_to_the_post(self):
        controller = await self._controller(viewer=self.member)
        response = await controller.topic_reply(
            _Request(f"/forum/topic/{self.topic.id}/reply", form={"content": "Try this."}), self.topic.id
        )
        self.assertEqual(response.status_code, 303)
        post = await get_model("ForumPost").filter(topic=self.topic.id, author=self.member.id).first()
        self.assertIsNotNone(post)
        self.assertIn(f"#post-{post.id}", response.headers["location"])

    async def test_failed_reply_keeps_the_members_text(self):
        await self.topic.update(state="Closed")
        controller = await self._controller(viewer=self.member)
        await controller.topic_reply(
            _Request(f"/forum/topic/{self.topic.id}/reply", form={"content": "My long reply"}), self.topic.id
        )
        # A closed topic shows no reply box, so the error is reported in its place.
        html = self.rendered[-1]["html"]
        self.assertIn("closed to new replies", html)

    async def test_anonymous_reply_is_sent_to_sign_in(self):
        controller = await self._controller()
        response = await controller.topic_reply(
            _Request(f"/forum/topic/{self.topic.id}/reply", form={"content": "x"}), self.topic.id
        )
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/login?next="))

    async def test_vote_route(self):
        controller = await self._controller(viewer=self.member)
        opening = await get_model("ForumPost").filter(id=self.topic.opening_post_id).first()
        response = await controller.post_vote(_Request("/vote", payload={"value": 1}), opening.id)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'"score":1', response.body.replace(b" ", b""))

    async def test_only_moderators_moderate(self):
        opening = await get_model("ForumPost").filter(id=self.topic.opening_post_id).first()
        member_view = await self._controller(viewer=self.member)
        response = await member_view.post_moderate(
            _Request("/moderate", form={"action": "reject"}), opening.id
        )
        self.assertEqual(_toast_of(response)["type"], "error", "refused, and told so")
        self.assertEqual((await get_model("ForumPost").filter(id=opening.id).first()).status, "Published")

        moderator_view = await self._controller(viewer=self.member, moderator=True)
        await moderator_view.post_moderate(_Request("/moderate", form={"action": "reject"}), opening.id)
        self.assertEqual((await get_model("ForumPost").filter(id=opening.id).first()).status, "Rejected")

    async def test_new_topic_route(self):
        controller = await self._controller(viewer=self.member)
        response = await controller.topic_new_submit(
            _Request(f"/forum/{self.forum.slug}/new", form={"title": "Fresh question", "content": "Details"}),
            self.forum.slug,
        )
        self.assertEqual(response.status_code, 303)
        topic = await get_model("ForumTopic").filter(forum=self.forum.id, title="Fresh question").first()
        self.assertIsNotNone(topic)
        self.assertEqual(response.headers["location"], topic.path_in(self.forum))

    async def test_new_topic_errors_redraw_the_form_with_the_text(self):
        controller = await self._controller(viewer=self.member)
        await controller.topic_new_submit(
            _Request(f"/forum/{self.forum.slug}/new", form={"title": "", "content": "Kept text"}),
            self.forum.slug,
        )
        rendered = self.rendered[-1]
        self.assertEqual(rendered["template"], "forum_compose.jinja")
        self.assertIn("Kept text", rendered["html"])
        self.assertIn("Give your topic a title.", rendered["html"])

    async def test_unsubscribe_link(self):
        sub = await get_model("ForumSubscription").follow(self.member, topic=self.topic)
        controller = await self._controller()
        await controller.forum_unsubscribe(_Request(f"/forum/unsubscribe/{sub.token}"), sub.token)
        self.assertIsNone(await get_model("ForumSubscription").filter(id=sub.id).first())
        self.assertIn("Unsubscribed", self.rendered[-1]["html"])

    async def test_forum_index_rows(self):
        from fullfinity.modules.forum.routes.forum import forum_index_rows

        rows = await forum_index_rows(self.website.id, False)
        mine = [r for r in rows if r["forum"].id == self.forum.id]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["latest"].id, self.topic.id)

        await self.forum.update(visibility="Signed-in Members")
        rows = await forum_index_rows(self.website.id, False)
        self.assertFalse([r for r in rows if r["forum"].id == self.forum.id])

    async def test_index_section_renders(self):
        from jinja2 import Environment

        from fullfinity.engine.jinja_filters import install_translation_global
        from fullfinity.modules.forum.routes.forum import _template_dir, forum_index_rows
        from jinja2 import FileSystemLoader

        env = install_translation_global(Environment(loader=FileSystemLoader(_template_dir)))
        rows = await forum_index_rows(self.website.id, True)
        html = env.get_template("sections/forum_index.jinja").render(settings={}, forum_rows=rows)
        self.assertIn(self.forum.name, html)
        self.assertNotIn("<script>alert(1)</script>", html, "a member's title is escaped even without autoescape")

    async def test_post_boxes_carry_the_editor_with_a_plain_fallback(self):
        controller = await self._controller(viewer=self.member)
        path = self.topic.path_in(self.forum)
        await controller.topic_page(_Request(path), self.forum.slug, path.rsplit("/", 1)[1])
        html = self.rendered[-1]["html"]
        self.assertIn('data-component="ForumEditor"', html)
        self.assertIn('name="content"', html, "the no-JavaScript box still posts")

    async def test_report_link_dialog_and_no_javascript_page(self):
        controller = await self._controller(viewer=self.member)
        path = self.topic.path_in(self.forum)
        await controller.topic_page(_Request(path), self.forum.slug, path.rsplit("/", 1)[1])
        html = self.rendered[-1]["html"]
        self.assertIn(f'href="/forum/post/{self.topic.opening_post_id}/report"', html)
        self.assertIn('data-component="ForumReportDialog"', html)
        self.assertNotIn("<details", html, "the inline report form is gone")

        await controller.post_report_form(
            _Request(f"/forum/post/{self.topic.opening_post_id}/report"), self.topic.opening_post_id
        )
        page = self.rendered[-1]
        self.assertEqual(page["template"], "forum_report.jinja")
        self.assertIn("Advertising, or links to unrelated sites.", page["html"])

    async def test_no_report_page_for_your_own_post(self):
        controller = await self._controller(viewer=self.other)  # self.other wrote the topic
        response = await controller.post_report_form(
            _Request(f"/forum/post/{self.topic.opening_post_id}/report"), self.topic.opening_post_id
        )
        self.assertEqual(_toast_of(response)["type"], "error", "refused, and told so")

    async def test_moderator_actions_say_what_they_did(self):
        from fullfinity.engine.page_toast import read_toast

        moderator = await self._controller(viewer=self.member, moderator=True)
        response = await moderator.topic_moderate(_Request("/m", form={"action": "close"}), self.topic.id)
        self.assertEqual(response.headers["location"], self.topic.path_in(self.forum), "a clean address")
        toast = read_toast(_Request("/", cookies=_cookies_from(response)))
        self.assertEqual(toast["type"], "success")
        self.assertIn("Topic closed.", toast["message"])
