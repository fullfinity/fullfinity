# SPDX-License-Identifier: Apache-2.0
"""ForumControllerWebsite — the public forum, drawn inside the website's theme and chrome.

Pages:
    /forum                              the forum index (an editable template page)
    /forum/<forum>                      a forum's topics — search, tag filter, sort, pages
    /forum/<forum>/new                  start a topic
    /forum/<forum>/<id>-<slug>          a topic and its posts

Every write is a POST that goes through the models' own entry points (`submit_topic`,
`submit_reply`, `ForumVote.cast`, `report`, `accept_answer`, …), so the rules — bans, the
posting rate, moderation, who may do what — live in one place and a route cannot skip them.
Routes run elevated because a visitor holds no ACL on these models; that is why each one
states its own gate (signed in, the author, a moderator) before acting.

Identity is `_signed_in_contact()`, never `env.user.contact`: the shared guest user has a
contact of its own, and treating it as a member would let every anonymous visitor post as
one person.
"""

import os
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from jinja2 import Environment

from fullfinity.engine.base import Q, UserError, env_ctx, get_model
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.env import Env
from fullfinity.engine.jinja_filters import install_translation_global, template_bytecode_cache
from fullfinity.engine.page_toast import redirect_with_toast
from fullfinity.engine.models import elevate
from fullfinity.engine.theme_templates import themeable_loader, themed_name
from fullfinity.engine.translation import t
from fullfinity.engine.utils import bounded_int

from ..models._constants import FLAG_REASONS
from ..models._format import plain_excerpt, render_post_html

_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
# autoescape=True, not select_autoescape(): the templates are `.jinja`, which
# select_autoescape() does NOT escape by default — and every topic title, member name and
# report note on these pages was typed by a stranger.
forum_jinja_env = install_translation_global(
    Environment(
        loader=themeable_loader(_template_dir),
        bytecode_cache=template_bytecode_cache(),
        autoescape=True,
    )
)

TOPICS_PER_PAGE = 20
EDITOR_BUNDLE_URL = "/forum/static/src/js/vendor/editor.bundle.js"
POSTS_PER_PAGE = 30
MODERATOR_GROUPS = ("forum_user_group", "forum_manager_group", "core_admin")
SORTS = ("latest", "top", "unanswered", "newest")

def _notices():
    """What each action tells the visitor afterwards, keyed by code — one vocabulary for the
    whole forum, delivered as a toast on the page the action redirects to."""
    return {
        "pending": ("info", t("Thanks! Your post will appear once a moderator has reviewed it.")),
        "reported": ("success", t("Thanks for the report. A moderator will take a look.")),
        "followed": ("success", t("You're following this. We'll email you when there's something new.")),
        "unfollowed": ("info", t("You're no longer following this.")),
        "deleted": ("info", t("Your post was deleted.")),
        "edited": ("success", t("Your changes were saved.")),
        "closed": ("success", t("Topic closed. Members can still read it, but not reply.")),
        "reopened": ("success", t("Topic reopened. Members can reply again.")),
        "pinned": ("success", t("Topic pinned to the top of the forum.")),
        "unpinned": ("info", t("Topic unpinned.")),
        "approved": ("success", t("Post approved. It's now visible to everyone.")),
        "rejected": ("info", t("Post rejected. Only moderators can see it now.")),
        "denied": ("danger", t("That action isn't available to you.")),
        "failed": ("danger", t("That didn't work. Please try again.")),
    }


def _visible_forums_query(website_id, signed_in):
    """Forums this site shows to this visitor: its own plus the ones shared by every site."""
    Forum = get_model("Forum")
    query = Forum.filter(active=True)
    if website_id:
        query = query.filter(Q(website__isnull=True) | Q(website=website_id))
    if not signed_in:
        query = query.filter(visibility="Everyone")
    return query


async def forum_index_rows(website_id, signed_in):
    """The rows the forum index shows: each forum with its counts and latest topic."""
    forums = await _visible_forums_query(website_id, signed_in).order_by("sequence ASC", "name ASC").all()
    Topic = get_model("ForumTopic")
    rows = []
    for forum in forums:
        latest = await (
            Topic.filter(forum=forum.id, status="Published")
            .order_by("last_activity_date DESC", "id DESC")
            .first()
        )
        rows.append(
            {
                "forum": forum,
                "path": forum.public_path(),
                "latest": latest,
                "latest_path": latest.path_in(forum) if latest else None,
            }
        )
    return rows


async def build_forum_index_preview_context(website):
    """The forum index section's context for the page builder's live preview.

    Named as the `forum_index` section template's `context_provider`: the same rows the
    /forum route feeds it, as an editor (who is signed in) would see them.
    """
    # Elevated like the route: the builder calls providers as the editor, who holds no forum
    # ACL, and a provider that raises leaves the preview silently empty.
    with elevate():
        return {"forum_rows": await forum_index_rows(website.id if website else None, True)}


def editor_props(value, placeholder, rows=6, element_id="forum-content"):
    """Props for the ForumEditor island — the rich-text editor that replaces a post's box.

    `value` is the stored markup (what the form posts); `html` is that same text rendered by
    the server's own formatter, which is what the editor opens on — so editing a post starts
    from exactly what readers see. Labels are translated here, in the reader's language.
    """
    return {
        "name": "content",
        "id": element_id,
        "value": value or "",
        "html": render_post_html(value) if value else "",
        "placeholder": placeholder,
        "rows": rows,
        "bundle_url": EDITOR_BUNDLE_URL,
        "labels": {
            "toolbar": t("Formatting"),
            "bold": t("Bold"),
            "italic": t("Italic"),
            "code": t("Code"),
            "code_block": t("Code block"),
            "link": t("Link"),
            "link_address": t("Link address"),
            "apply": t("Apply"),
            "remove_link": t("Remove link"),
            "cancel": t("Cancel"),
            "quote": t("Quote"),
            "list": t("Bulleted list"),
        },
    }


def report_reasons():
    """The reasons a member can give, each with a line saying what it covers — in the
    reader's language. Values are the stored FLAG_REASONS."""
    hints = {
        "Spam": t("Advertising, or links to unrelated sites."),
        "Abusive or Offensive": t("Harassment, hate, or personal attacks."),
        "Off-Topic": t("Doesn't belong in this forum or this topic."),
        "Something Else": t("Tell the moderators below."),
    }
    labels = {
        "Spam": t("Spam"),
        "Abusive or Offensive": t("Abusive or Offensive"),
        "Off-Topic": t("Off-Topic"),
        "Something Else": t("Something Else"),
    }
    return [{"value": r, "label": labels[r], "hint": hints[r]} for r in FLAG_REASONS]


_TOAST_TYPES = {"success": "success", "info": "info", "danger": "error"}


def _toast_redirect(path, code, anchor=""):
    """Redirect to `path` and tell the visitor what happened there, as the site's toast
    (engine/page_toast.py) — the message from the forum's own vocabulary above."""
    level, message = _notices()[code]
    return redirect_with_toast(f"{path}{anchor}", message, _TOAST_TYPES[level])


class ForumControllerWebsite(Controller):
    __inherit__ = "web"

    # ------------------------------------------------------------------ identity

    async def _forum_viewer(self):
        """(contact or None, is_moderator) for this request."""
        contact = await self._signed_in_contact()
        groups = await self._group_names()
        return contact, any(g in groups for g in MODERATOR_GROUPS)

    def _login_redirect(self, path):
        return RedirectResponse(url=f"/login?next={quote(path)}", status_code=303)

    # ------------------------------------------------------------------ lookups

    async def _forum_or_404(self, website, forum_slug, signed_in):
        """The forum at this slug on this site. Members-only forums answer an anonymous
        visitor with None-and-a-login-prompt rather than a 404, so a shared link says
        "sign in" instead of pretending the forum does not exist."""
        Forum = get_model("Forum")
        query = Forum.filter(slug=forum_slug, active=True)
        if website:
            query = query.filter(Q(website__isnull=True) | Q(website=website.id))
        forum = await query.first()
        if not forum:
            raise HTTPException(status_code=404, detail="Forum not found")
        return forum, (forum.visibility == "Signed-in Members" and not signed_in)

    async def _topic_or_404(self, topic_id, contact, is_moderator):
        topic = await get_model("ForumTopic").filter(id=topic_id).prefetch_related("forum").first()
        if not topic or not topic.forum.active:
            raise HTTPException(status_code=404, detail="Topic not found")
        if topic.status == "Published" or is_moderator:
            return topic
        # A Pending topic is visible to the member who started it, so they can see it is
        # waiting rather than wonder whether it was lost.
        if topic.status == "Pending" and contact and topic.author_id == contact.id:
            return topic
        raise HTTPException(status_code=404, detail="Topic not found")

    async def _post_or_404(self, post_id):
        post = await get_model("ForumPost").filter(id=post_id).prefetch_related("topic").first()
        if not post:
            raise HTTPException(status_code=404, detail="Post not found")
        return post

    # ------------------------------------------------------------------ rendering

    async def _render_in_chrome(self, request, path, page_kwargs, template_name, context):
        website = await self._get_website_for_request(request)
        mock_page = self._create_dynamic_page(website=website, **page_kwargs)
        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(mock_page, [], request_context)
        render_context.update(context)
        content = forum_jinja_env.get_template(themed_name(template_name)).render(**render_context)
        html = await self._render_page(mock_page, [content], render_context)
        return await self._build_response(request, html, request_context)

    async def _render_members_only(self, request, path, forum):
        return await self._render_in_chrome(
            request,
            path,
            {"name": forum.name, "seo_noindex": True},
            "forum_notice.jinja",
            {
                "forum": forum,
                "notice_title": t("Members only"),
                "notice_text": t("Sign in to read and join the conversations in this forum."),
                "login_url": f"/login?next={quote('/' + path)}",
            },
        )

    # ------------------------------------------------------------------ index

    @route("/forum", methods=["GET"], auth="public")
    async def forum_index(self, request: Request):
        return await self._render_forum_index(request)

    # The index is a route-backed template page; the builder previews a page at its sentinel
    # slug, so without this alias the canvas would show a 404 for the very page it edits.
    @route("/__forum__", methods=["GET"], auth="public")
    async def forum_index_builder_preview(self, request: Request):
        return await self._render_forum_index(request)

    async def _render_forum_index(self, request: Request):
        self._current_request = request
        await self._load_preview_state(request)
        db_result = await self._handle_database_selection(request, "forum")
        if db_result is not None:
            return db_result
        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            contact, _ = await self._forum_viewer()
            mock_page = self._create_dynamic_page(
                website=website,
                name=t("Forum"),
                meta_description=t("Ask questions, share what you know and join the conversation."),
            )
            request_context = await self._get_request_context(request, "forum")
            render_context = await self._build_render_context(mock_page, [], request_context)
            render_context["forum_rows"] = await forum_index_rows(website.id, contact is not None)
            html = await self._render_template_page(request, "forum", website, mock_page, render_context)
            return await self._build_response(request, html, request_context)

    # ------------------------------------------------------------------ unsubscribe

    # Declared before the /forum/<forum>/<topic> page so the literal segment wins; the slug
    # is also reserved on Forum, so no forum can be named into this address.
    @route("/forum/unsubscribe/{token}", methods=["GET"], auth="public")
    async def forum_unsubscribe(self, request: Request, token: str):
        """One-click unsubscribe from an email: ends exactly the subscription it was sent for."""
        db_result = await self._handle_database_selection(request, f"forum/unsubscribe/{token}")
        if db_result is not None:
            return db_result
        with elevate():
            sub = await get_model("ForumSubscription").filter(token=token).prefetch_related("forum", "topic").first()
            if sub:
                what = sub.topic.title if sub.topic else (sub.forum.name if sub.forum else "")
                await sub.delete()
                title, text = t("Unsubscribed"), t("You won't get any more emails about {what}.", what=what)
            else:
                title, text = t("Already unsubscribed"), t("This link has already been used, so there's nothing left to do.")
            return await self._render_in_chrome(
                request,
                "forum/unsubscribe",
                {"name": title, "seo_noindex": True},
                "forum_notice.jinja",
                {"notice_title": title, "notice_text": text, "forum": None, "login_url": None},
            )

    # ------------------------------------------------------------------ topic actions

    @route("/forum/topic/{topic_id}/reply", methods=["POST"], auth="public")
    async def topic_reply(self, request: Request, topic_id: int):
        form = await request.form()
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            topic = await self._topic_or_404(topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            if contact is None:
                return self._login_redirect(path)
            parent = None
            parent_id = bounded_int(form.get("parent_id"), default=0, minimum=0)
            if parent_id:
                parent = await get_model("ForumPost").filter(id=parent_id).first()
            try:
                post = await get_model("ForumPost").submit_reply(
                    topic, contact, form.get("content", ""), parent=parent, trusted=is_moderator
                )
            except UserError as exc:
                # Re-draw the topic with the member's text still in the box — a redirect
                # would throw away whatever they just wrote.
                return await self._render_topic(
                    request, topic, page=None, reply_error=str(exc), reply_draft=form.get("content", "")
                )
        if post.status != "Published":
            return _toast_redirect(path, "pending", "#reply")
        last_page = await self._page_of_post(topic, post)
        page_q = f"?page={last_page}" if last_page > 1 else ""
        return RedirectResponse(url=f"{path}{page_q}#post-{post.id}", status_code=303)

    @route("/forum/topic/{topic_id}/follow", methods=["POST"], auth="public")
    async def topic_follow(self, request: Request, topic_id: int):
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            topic = await self._topic_or_404(topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            if contact is None:
                return self._login_redirect(path)
            Sub = get_model("ForumSubscription")
            if await Sub.is_following(contact, topic=topic):
                await Sub.unfollow(contact, topic=topic)
                code = "unfollowed"
            else:
                await Sub.follow(contact, topic=topic)
                code = "followed"
        return _toast_redirect(path, code)

    @route("/forum/topic/{topic_id}/moderate", methods=["POST"], auth="public")
    async def topic_moderate(self, request: Request, topic_id: int):
        form = await request.form()
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            topic = await self._topic_or_404(topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            if not is_moderator:
                return _toast_redirect(path, "denied")
            action = form.get("action")
            vals = {
                "close": {"state": "Closed"},
                "reopen": {"state": "Open"},
                "pin": {"pinned": True},
                "unpin": {"pinned": False},
            }.get(action)
            if vals is None:
                return _toast_redirect(path, "failed")
            await topic.update(**vals)
        code = {"close": "closed", "reopen": "reopened", "pin": "pinned", "unpin": "unpinned"}[action]
        return _toast_redirect(path, code)

    # ------------------------------------------------------------------ post actions

    @route("/forum/post/{post_id}/vote", methods=["POST"], auth="public")
    async def post_vote(self, request: Request, post_id: int):
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        value = bounded_int(payload.get("value"), default=0, minimum=-1, maximum=1)
        with elevate():
            contact, _ = await self._forum_viewer()
            if contact is None:
                return JSONResponse({"ok": False, "error": t("Sign in to vote.")}, status_code=401)
            post = await self._post_or_404(post_id)
            try:
                result = await get_model("ForumVote").cast(post, contact, value)
            except UserError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, **result})

    @route("/forum/post/{post_id}/accept", methods=["POST"], auth="public")
    async def post_accept(self, request: Request, post_id: int):
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            post = await self._post_or_404(post_id)
            topic = await self._topic_or_404(post.topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            if contact is None:
                return self._login_redirect(path)
            try:
                await topic.accept_answer(post, contact, is_moderator=is_moderator)
            except UserError:
                return _toast_redirect(path, "denied")
        return RedirectResponse(url=f"{path}#post-{post.id}", status_code=303)

    @route("/forum/post/{post_id}/report", methods=["GET"], auth="public")
    async def post_report_form(self, request: Request, post_id: int):
        """The report form as a page — what the Report link opens without JavaScript."""
        db_result = await self._handle_database_selection(request, f"forum/post/{post_id}/report")
        if db_result is not None:
            return db_result
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            post = await self._post_or_404(post_id)
            topic = await self._topic_or_404(post.topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            if contact is None:
                return self._login_redirect(f"/forum/post/{post_id}/report")
            if post.author_id == contact.id or post.status != "Published":
                return _toast_redirect(path, "denied")
            return await self._render_in_chrome(
                request,
                f"forum/post/{post_id}/report",
                {"name": t("Report this post"), "seo_noindex": True},
                "forum_report.jinja",
                {
                    "forum": topic.forum,
                    "post_id": post.id,
                    "excerpt": plain_excerpt(post.content, 200),
                    "reasons": report_reasons(),
                    "cancel_url": f"{path}#post-{post.id}",
                },
            )

    @route("/forum/post/{post_id}/report", methods=["POST"], auth="public")
    async def post_report(self, request: Request, post_id: int):
        form = await request.form()
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            post = await self._post_or_404(post_id)
            topic = await self._topic_or_404(post.topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            if contact is None:
                return self._login_redirect(path)
            if await get_model("ForumBan").is_banned(contact.id):
                return _toast_redirect(path, "denied")
            try:
                await post.report(contact, form.get("reason"), form.get("note"))
            except UserError:
                return _toast_redirect(path, "denied")
        return _toast_redirect(path, "reported")

    @route("/forum/post/{post_id}/delete", methods=["POST"], auth="public")
    async def post_delete(self, request: Request, post_id: int):
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            post = await self._post_or_404(post_id)
            topic = await self._topic_or_404(post.topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            forum_path = topic.forum.public_path()
            try:
                removed_topic = await post.delete_by_author(contact)
            except UserError:
                return _toast_redirect(path, "denied")
        target = forum_path if removed_topic else path
        return _toast_redirect(target, "deleted")

    @route("/forum/post/{post_id}/moderate", methods=["POST"], auth="public")
    async def post_moderate(self, request: Request, post_id: int):
        form = await request.form()
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            post = await self._post_or_404(post_id)
            topic = await self._topic_or_404(post.topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            if not is_moderator:
                return _toast_redirect(path, "denied")
            action = form.get("action")
            try:
                if action == "approve":
                    await post.action_approve()
                elif action == "reject":
                    await post.action_reject()
                else:
                    return _toast_redirect(path, "failed")
            except UserError:
                return _toast_redirect(path, "failed")
        code = "approved" if action == "approve" else "rejected"
        return _toast_redirect(path, code, f"#post-{post.id}")

    @route("/forum/post/{post_id}/edit", methods=["GET"], auth="public")
    async def post_edit_form(self, request: Request, post_id: int):
        db_result = await self._handle_database_selection(request, f"forum/post/{post_id}/edit")
        if db_result is not None:
            return db_result
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            post = await self._post_or_404(post_id)
            topic = await self._topic_or_404(post.topic_id, contact, is_moderator)
            if contact is None:
                return self._login_redirect(f"/forum/post/{post_id}/edit")
            if post.author_id != contact.id:
                return _toast_redirect(topic.path_in(topic.forum), "denied")
            return await self._render_compose(request, topic.forum, post=post, topic=topic, content=post.content)

    @route("/forum/post/{post_id}/edit", methods=["POST"], auth="public")
    async def post_edit_submit(self, request: Request, post_id: int):
        form = await request.form()
        with elevate():
            contact, is_moderator = await self._forum_viewer()
            post = await self._post_or_404(post_id)
            topic = await self._topic_or_404(post.topic_id, contact, is_moderator)
            path = topic.path_in(topic.forum)
            if contact is None:
                return self._login_redirect(path)
            title = form.get("title")
            try:
                await post.edit_by_author(contact, form.get("content", ""))
                # The opening post's author owns the topic's title too; edit_by_author has
                # just established that this is them.
                if post.is_opening and title and title.strip() and title.strip() != topic.title:
                    await topic.update(title=title.strip()[:255])
                    topic = await get_model("ForumTopic").filter(id=topic.id).prefetch_related("forum").first()
                    path = topic.path_in(topic.forum)
            except UserError as exc:
                return await self._render_compose(
                    request, topic.forum, post=post, topic=topic,
                    title=title, content=form.get("content", ""), error=str(exc),
                )
        return _toast_redirect(path, "edited", f"#post-{post.id}")

    # ------------------------------------------------------------------ forum pages

    @route("/forum/{forum_slug}", methods=["GET"], auth="public")
    async def forum_page(self, request: Request, forum_slug: str):
        self._current_request = request
        path = f"forum/{forum_slug}"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result
        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            contact, is_moderator = await self._forum_viewer()
            forum, locked = await self._forum_or_404(website, forum_slug, contact is not None)
            if locked:
                return await self._render_members_only(request, path, forum)
            return await self._render_forum(request, forum, contact, is_moderator)

    @route("/forum/{forum_slug}/follow", methods=["POST"], auth="public")
    async def forum_follow(self, request: Request, forum_slug: str):
        with elevate():
            website = await self._get_website_for_request(request)
            contact, _ = await self._forum_viewer()
            forum, locked = await self._forum_or_404(website, forum_slug, contact is not None)
            path = forum.public_path()
            if contact is None or locked:
                return self._login_redirect(path)
            Sub = get_model("ForumSubscription")
            if await Sub.is_following(contact, forum=forum):
                await Sub.unfollow(contact, forum=forum)
                code = "unfollowed"
            else:
                await Sub.follow(contact, forum=forum)
                code = "followed"
        return _toast_redirect(path, code)

    @route("/forum/{forum_slug}/new", methods=["GET"], auth="public")
    async def topic_new_form(self, request: Request, forum_slug: str):
        path = f"forum/{forum_slug}/new"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result
        with elevate():
            website = await self._get_website_for_request(request)
            contact, is_moderator = await self._forum_viewer()
            forum, _ = await self._forum_or_404(website, forum_slug, contact is not None)
            if contact is None:
                return self._login_redirect("/" + path)
            if forum.topic_policy == "Moderators Only" and not is_moderator:
                return _toast_redirect(forum.public_path(), "denied")
            return await self._render_compose(request, forum)

    @route("/forum/{forum_slug}/new", methods=["POST"], auth="public")
    async def topic_new_submit(self, request: Request, forum_slug: str):
        form = await request.form()
        with elevate():
            website = await self._get_website_for_request(request)
            contact, is_moderator = await self._forum_viewer()
            forum, _ = await self._forum_or_404(website, forum_slug, contact is not None)
            if contact is None:
                return self._login_redirect(f"/forum/{forum_slug}/new")
            tag_ids = [bounded_int(v, default=0) for v in form.getlist("tag_ids")]
            tag_ids = [
                tag.id for tag in await get_model("ForumTag").filter(id__in=[i for i in tag_ids if i], active=True).all()
            ]
            try:
                topic = await get_model("ForumTopic").submit_topic(
                    forum, contact, form.get("title", ""), form.get("content", ""),
                    tag_ids=tag_ids, trusted=is_moderator,
                )
            except UserError as exc:
                return await self._render_compose(
                    request, forum, title=form.get("title", ""), content=form.get("content", ""),
                    tag_ids=tag_ids, error=str(exc),
                )
            path = topic.path_in(forum)
            pending = topic.status != "Published"
        return _toast_redirect(path, "pending") if pending else RedirectResponse(url=path, status_code=303)

    @route("/forum/{forum_slug}/{topic_ref}", methods=["GET"], auth="public")
    async def topic_page(self, request: Request, forum_slug: str, topic_ref: str):
        self._current_request = request
        path = f"forum/{forum_slug}/{topic_ref}"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result
        head = topic_ref.split("-", 1)[0]
        if not head.isdigit():
            raise HTTPException(status_code=404, detail="Topic not found")
        with elevate():
            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")
            contact, is_moderator = await self._forum_viewer()
            forum, locked = await self._forum_or_404(website, forum_slug, contact is not None)
            if locked:
                return await self._render_members_only(request, path, forum)
            topic = await self._topic_or_404(int(head), contact, is_moderator)
            if topic.forum_id != forum.id:
                raise HTTPException(status_code=404, detail="Topic not found")
            canonical = topic.path_in(forum)
            if f"/{path}" != canonical:
                # An old title, a moved topic or a bare id: one address per topic.
                query = f"?{request.url.query}" if request.url.query else ""
                return RedirectResponse(url=f"{canonical}{query}", status_code=301)
            if topic.status == "Published" and (contact is None or contact.id != topic.author_id):
                await topic.register_view()
            page = bounded_int(request.query_params.get("page"), default=1)
            return await self._render_topic(request, topic, page=page)

    # ------------------------------------------------------------------ page bodies

    async def _render_forum(self, request, forum, contact, is_moderator):
        Topic = get_model("ForumTopic")
        q = (request.query_params.get("q") or "").strip()[:200]
        tag_slug = (request.query_params.get("tag") or "").strip()
        sort = request.query_params.get("sort") or "latest"
        if sort not in SORTS:
            sort = "latest"
        page = bounded_int(request.query_params.get("page"), default=1)

        query = Topic.filter(forum=forum.id)
        if is_moderator:
            query = query.filter(status__in=["Published", "Pending"])
        elif contact is not None:
            query = query.filter(Q(status="Published") | (Q(status="Pending") & Q(author=contact.id)))
        else:
            query = query.filter(status="Published")
        if q:
            query = query.filter(Q(title__icontains=q) | Q(posts__content__icontains=q))
        current_tag = None
        if tag_slug:
            current_tag = await get_model("ForumTag").filter(slug=tag_slug, active=True).first()
            if current_tag:
                query = query.filter(tags__id=current_tag.id)
        if sort == "unanswered":
            query = query.filter(reply_count=0)
            if forum.forum_type == "Questions & Answers":
                query = query.filter(is_solved=False)

        order = {
            "latest": ("pinned DESC", "last_activity_date DESC", "id DESC"),
            "newest": ("created_date DESC", "id DESC"),
            "top": ("score DESC", "reply_count DESC", "id DESC"),
            "unanswered": ("created_date DESC", "id DESC"),
        }[sort]
        total = await query.count()
        total_pages = max(1, (total + TOPICS_PER_PAGE - 1) // TOPICS_PER_PAGE)
        page = min(page, total_pages)
        topics = await (
            query.prefetch_related("author", "tags", "opening_post")
            .order_by(*order)
            .limit(TOPICS_PER_PAGE)
            .offset((page - 1) * TOPICS_PER_PAGE)
            .all()
        )
        rows = [
            {
                "topic": topic,
                "path": topic.path_in(forum),
                "excerpt": plain_excerpt(topic.opening_post.content if topic.opening_post else "", 160),
            }
            for topic in topics
        ]
        tags = await get_model("ForumTag").filter(active=True).order_by("name ASC").all()
        following = await get_model("ForumSubscription").is_following(contact, forum=forum)

        def page_url(n):
            params = []
            if q:
                params.append(f"q={quote(q)}")
            if current_tag:
                params.append(f"tag={current_tag.slug}")
            if sort != "latest":
                params.append(f"sort={sort}")
            if n > 1:
                params.append(f"page={n}")
            return forum.public_path() + ("?" + "&".join(params) if params else "")

        def sort_url(s):
            params = [f"tag={current_tag.slug}"] if current_tag else []
            if q:
                params.append(f"q={quote(q)}")
            if s != "latest":
                params.append(f"sort={s}")
            return forum.public_path() + ("?" + "&".join(params) if params else "")

        path = f"forum/{forum.slug}"
        return await self._render_in_chrome(
            request,
            path,
            {
                "name": forum.name,
                "section": t("Forum"),
                "meta_description": plain_excerpt(forum.description, 160) or None,
                "seo_noindex": forum.visibility != "Everyone" or bool(q) or bool(current_tag) or page > 1,
            },
            "forum_topics.jinja",
            {
                "forum": forum,
                "is_qa": forum.forum_type == "Questions & Answers",
                "rows": rows,
                "tags": tags,
                "current_tag": current_tag,
                "search": q,
                "sort": sort,
                "sort_url": sort_url,
                "member": contact,
                "is_moderator": is_moderator,
                "following": following,
                "can_start_topic": forum.topic_policy == "Any Member" or is_moderator,
                "login_url": f"/login?next={quote('/' + path)}",
                "pagination": {
                    "page": page,
                    "total_pages": total_pages,
                    "prev_url": page_url(page - 1) if page > 1 else None,
                    "next_url": page_url(page + 1) if page < total_pages else None,
                },
            },
        )

    def _visible_posts_query(self, topic, contact, is_moderator):
        ForumPost = get_model("ForumPost")
        query = ForumPost.filter(topic=topic.id)
        if is_moderator:
            return query
        if contact is not None:
            return query.filter(Q(status="Published") | (Q(status="Pending") & Q(author=contact.id)))
        return query.filter(status="Published")

    def _post_order(self, topic):
        if topic.forum.forum_type == "Questions & Answers":
            return ("is_opening DESC", "score DESC", "created_date ASC", "id ASC")
        return ("created_date ASC", "id ASC")

    async def _page_of_post(self, topic, post):
        """The page of the topic a just-posted reply lands on (it is always the newest)."""
        if topic.forum.forum_type == "Questions & Answers":
            return 1
        count = await get_model("ForumPost").filter(topic=topic.id, status="Published").count()
        return max(1, (count + POSTS_PER_PAGE - 1) // POSTS_PER_PAGE)

    async def _render_topic(self, request, topic, page, reply_error=None, reply_draft=""):
        forum = topic.forum
        contact, is_moderator = await self._forum_viewer()
        is_qa = forum.forum_type == "Questions & Answers"

        base = self._visible_posts_query(topic, contact, is_moderator)
        accepted = None
        if is_qa:
            accepted = await base.filter(is_accepted=True, status="Published").first()
            if accepted:
                base = base.filter(id__neq=accepted.id)
        total = await base.count()
        total_pages = max(1, (total + POSTS_PER_PAGE - 1) // POSTS_PER_PAGE)
        if page is None:
            page = total_pages if not is_qa else 1
        page = min(max(page, 1), total_pages)
        posts = await (
            base.prefetch_related("author", "parent", "parent__author")
            .order_by(*self._post_order(topic))
            .limit(POSTS_PER_PAGE)
            .offset((page - 1) * POSTS_PER_PAGE)
            .all()
        )
        if accepted and page == 1:
            await accepted.fetch_related("author", "parent")
            # Straight after the question, where the reader is looking for it.
            opening = [p for p in posts if p.is_opening]
            rest = [p for p in posts if not p.is_opening]
            posts = opening + [accepted] + rest

        my_votes = {}
        if contact is not None and posts:
            votes = await get_model("ForumVote").filter(post__in=[p.id for p in posts], voter=contact.id).all()
            my_votes = {v.post_id: v.value for v in votes}
        banned = contact is not None and await get_model("ForumBan").is_banned(contact.id)

        cards = []
        for post in posts:
            mine = contact is not None and post.author_id == contact.id
            cards.append(
                {
                    "post": post,
                    "html": render_post_html(post.content),
                    "is_mine": mine,
                    "is_accepted": is_qa and post.is_accepted,
                    "can_accept": is_qa and not post.is_opening and post.status == "Published"
                    and (is_moderator or (contact is not None and topic.author_id == contact.id)),
                    "vote_props": {
                        "url": f"/forum/post/{post.id}/vote",
                        "score": post.score,
                        "mine": my_votes.get(post.id, 0),
                        "can_vote": contact is not None and not mine and not banned and post.status == "Published",
                        "allow_down": is_qa,
                        "signed_in": contact is not None,
                        "labels": {
                            "up": t("Vote up") if is_qa else t("Like"),
                            "down": t("Vote down"),
                            "sign_in": t("Sign in to vote."),
                        },
                    },
                    "parent_excerpt": plain_excerpt(post.parent.content, 90) if post.parent else "",
                }
            )

        tags = await get_model("ForumTag").filter(topics__id=topic.id).order_by("name ASC").all()
        following = await get_model("ForumSubscription").is_following(contact, topic=topic)
        opening = await get_model("ForumPost").filter(id=topic.opening_post_id).first() if topic.opening_post_id else None
        path = topic.path_in(forum)

        def page_url(n):
            return path + (f"?page={n}" if n > 1 else "")

        return await self._render_in_chrome(
            request,
            path.lstrip("/"),
            {
                "name": topic.title,
                "section": forum.name,
                "meta_description": plain_excerpt(opening.content if opening else "", 160) or None,
                "seo_noindex": forum.visibility != "Everyone" or topic.status != "Published",
                "canonical_url": path if page == 1 else page_url(page),
            },
            "forum_topic.jinja",
            {
                "forum": forum,
                "topic": topic,
                "is_qa": is_qa,
                "tags": tags,
                "cards": cards,
                "member": contact,
                "is_moderator": is_moderator,
                "banned": banned,
                "following": following,
                "can_reply": contact is not None and not banned and (topic.state == "Open" or is_moderator)
                and topic.status == "Published",
                "reply_error": reply_error,
                "reply_editor": editor_props(
                    reply_draft,
                    t("Share your answer…") if is_qa else t("Write a reply…"),
                    rows=6,
                    element_id="reply-content",
                ),
                "report_dialog": {
                    "reasons": report_reasons(),
                    "labels": {
                        "title": t("Report this post"),
                        "question": t("What is wrong with it?"),
                        "note": t("Anything a moderator should know?"),
                        "optional": t("(optional)"),
                        "cancel": t("Cancel"),
                        "send": t("Send report"),
                        "close": t("Close"),
                    },
                },
                "login_url": f"/login?next={quote(path)}",
                "pagination": {
                    "page": page,
                    "total_pages": total_pages,
                    "prev_url": page_url(page - 1) if page > 1 else None,
                    "next_url": page_url(page + 1) if page < total_pages else None,
                },
            },
        )

    async def _render_compose(self, request, forum, post=None, topic=None, title=None, content="", tag_ids=None, error=None):
        """The new-topic form, or the edit form for an existing post."""
        editing = post is not None
        tags = await get_model("ForumTag").filter(active=True).order_by("name ASC").all()
        if editing:
            action = f"/forum/post/{post.id}/edit"
            heading = t("Edit post")
            cancel = f"{topic.path_in(forum)}#post-{post.id}"
            title = topic.title if title is None and post.is_opening else title
        else:
            action = f"/forum/{forum.slug}/new"
            heading = t("New question") if forum.forum_type == "Questions & Answers" else t("New topic")
            cancel = forum.public_path()
        return await self._render_in_chrome(
            request,
            action.lstrip("/"),
            {"name": heading, "seo_noindex": True},
            "forum_compose.jinja",
            {
                "forum": forum,
                "heading": heading,
                "form_action": action,
                "cancel_url": cancel,
                "show_title": not editing or post.is_opening,
                "show_tags": not editing and bool(tags),
                "tags": tags,
                "selected_tag_ids": set(tag_ids or []),
                "title_value": title or "",
                "content_editor": editor_props(
                    content,
                    t("Include the details someone would need to help you.")
                    if forum.forum_type == "Questions & Answers"
                    else t("Share your thoughts…"),
                    rows=10,
                ),
                "error": error,
                "editing": editing,
                "is_qa": forum.forum_type == "Questions & Answers",
            },
        )

    # ------------------------------------------------------------------ sitemap

    async def collect_content_sitemap_urls(self, website, base):
        """Public forums and their published topics. Members-only forums are left out:
        a sitemap that lists a page a crawler cannot read only earns soft-404s."""
        urls = await super().collect_content_sitemap_urls(website, base)
        env = env_ctx.get()
        if "Forum" not in Env._model_caches.get(env.db_name, {}):
            return urls
        forums = await _visible_forums_query(website.id if website else None, False).all()
        if not forums:
            return urls
        urls.append((f"{base}/forum", None))
        by_id = {f.id: f for f in forums}
        for forum in forums:
            urls.append((f"{base}{forum.public_path()}", None))
        topics = await get_model("ForumTopic").filter(forum__in=list(by_id), status="Published").all()
        for topic in topics:
            urls.append((f"{base}{topic.path_in(by_id[topic.forum_id])}", topic.last_activity_date))
        return urls
