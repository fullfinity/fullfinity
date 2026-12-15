# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Knowledge base — a public help center owned by helpdesk (not a fork of blog).

Deliberately a small, support-shaped model: categories of published articles with a
content body and "was this helpful?" counters that feed deflection. Search is the model's
declared search set (title, summary, body), ranked by where the words land; the same answer
powers the help center's search page, its suggest-while-typing box, the in-app Help panel and
the assistant.
"""

import html
import re

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


def _slugify(text: str) -> str:
    text = (text or "").lower().strip()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "article"


# How much of one article the plain-text form carries. The longest shipped article is well
# under this; the cap is for a hand-written one pasted in whole, which would otherwise fill a
# caller's context with one page.
_TEXT_LIMIT = 12000

_BLOCK_BREAK = re.compile(r"<\s*(?:br|/p|/h[1-6]|/div|/tr|/table|/ul|/ol)\s*/?>", re.I)
_TAG = re.compile(r"<[^>]+>")


def article_text(content: str) -> str:
    """An article's HTML as plain text that keeps what the writing convention marks.

    Help articles put every ON-SCREEN LABEL in `<strong>` (WRITING.md) — that is what makes
    them checkable against the screens. Read as bare text that distinction is lost, and a
    reader that needs to tell "the button called Create Credit Note" from the sentence around
    it (the assistant, which quotes labels exactly) cannot. So `<strong>` becomes `**…**`,
    list items become lines, table cells are kept apart, and images — which carry nothing
    a text reader can use — are dropped.
    """
    if not content:
        return ""
    text = re.sub(r"<\s*strong[^>]*>(.*?)<\s*/\s*strong\s*>", r"**\1**", content, flags=re.I | re.S)
    text = re.sub(r"<\s*li[^>]*>", "\n- ", text, flags=re.I)
    text = re.sub(r"<\s*h[1-6][^>]*>", "\n\n", text, flags=re.I)
    text = re.sub(r"<\s*/\s*t[dh]\s*>", " | ", text, flags=re.I)
    text = _BLOCK_BREAK.sub("\n", text)
    text = html.unescape(_TAG.sub("", text))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:_TEXT_LIMIT]


class KbCategory(Model):
    _verbose_name = "Help Category"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    sequence = Integer(default=10, description="Sequence")
    description = Char(max_length=500, description="Description")
    icon = Char(max_length=100, default="bi-folder", description="Icon")

    def url_slug(self) -> str:
        """The category's handle in a URL (`/help/category/<slug>`) and the `app` tag a
        client ranks by — derived from the name, so there is no column to fall out of date."""
        text = re.sub(r"[^a-z0-9]+", "-", (self.name or "").lower().strip()).strip("-")
        return text or "category"


class KbArticle(Model):
    _verbose_name = "Help Article"
    _name_field = "title"
    _order_by = ["sequence ASC", "title ASC"]
    _track = True
    _collaborate = True

    title = Char(max_length=255, required=True, index=True, description="Title")
    slug = Char(max_length=255, unique=True, index=True, description="URL Slug")
    category = ManyToOne(
        "KbCategory",
        related_name="articles",
        on_delete="SET NULL",
        description="Category",
    )
    # Which company owns this article. The public help center only shows a website
    # the articles for that website's company; an article left blank is treated as
    # shared and shows on every company's help center. Auto-gated to multi-company.
    company = ManyToOne(
        "Company",
        related_name="kb_articles",
        on_delete="CASCADE",
        description="Company",
        default=lambda self: env_ctx.get().default_company_id,
    )
    summary = Text(description="Summary", hint="Shown in search results and listings.", searchable=True)
    content = Text(description="Content", hint="The article body (HTML allowed).", searchable=True)
    is_published = Boolean(default=False, description="Published")
    sequence = Integer(default=10, description="Sequence")

    view_count = Integer(default=0, description="Views")
    helpful_yes = Integer(default=0, description="Helpful (yes)")
    helpful_no = Integer(default=0, description="Helpful (no)")

    async def create(cls, records):
        for vals in records:
            if not vals.get("slug") and vals.get("title"):
                vals["slug"] = await cls._unique_slug(_slugify(vals["title"]))
        return await super().create(records)

    async def _unique_slug(cls, base):
        slug, n = base, 2
        while await cls.filter(slug=slug).first():
            slug = f"{base}-{n}"
            n += 1
        return slug

    async def register_helpful(self, helpful: bool):
        if helpful:
            await self.update(helpful_yes=(self.helpful_yes) + 1)
        else:
            await self.update(helpful_no=(self.helpful_no) + 1)

    async def register_view(self):
        await self.update(view_count=(self.view_count) + 1)

    async def search(cls, term, limit=10, published_only=True, company_id=None, app=None):
        """The articles `term` finds, best first — every searcher of the help center asks this.

        WHAT matches is the declared search set (`search_q`): every word must appear in the
        title, the summary or the body, markup ignored. HOW they rank is where the words land —
        a word in the title says more about what an article is for than the same word in
        passing in its body — then the article in the caller's app (`app`: a tag containing
        the category's slug, such as the open app's menu identifier), then the curated order.
        With no term the curated order stands, the caller's app first.

        `company_id` limits the result to that company plus company-less (shared) articles.
        """
        term = (term or "").strip()
        q = Q()
        if published_only:
            q = q & Q(is_published=True)
        if company_id is not None:
            q = q & (Q(company=company_id) | Q(company__isnull=True))
        if term:
            q = q & cls.search_q(term)
        candidates = await (
            cls.filter(q).prefetch_related("category").order_by("sequence ASC", "title ASC").all()
        )
        words = [word for word in re.split(r"\W+", term.lower()) if word]

        def rank(position, article):
            title = (article.title or "").lower()
            summary = (article.summary or "").lower()
            body = article_text(article.content).lower()
            score = sum(
                3 * (word in title) + 2 * (word in summary) + (word in body) for word in words
            )
            return (-score, not article.in_app(app), position)

        ranked = sorted(enumerate(candidates), key=lambda pair: rank(*pair))
        return [article for _, article in ranked][:limit]

    def article_text(cls, content) -> str:
        """`content` as plain text with its on-screen labels still marked (`article_text`)."""
        return article_text(content)

    def in_app(self, app) -> bool:
        """Whether this article belongs to the app a client named (see `search`)."""
        return bool(app and self.category and self.category.url_slug() in app)
