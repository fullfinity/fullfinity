"""Knowledge base — a public help center owned by helpdesk (not a fork of blog).

Deliberately a small, support-shaped model: categories of published articles with a
content body and "was this helpful?" counters that feed deflection. Search is a simple
title/content match; the same query powers the suggest-while-typing API.
"""

import re

from fullfinity.engine.base import *


def _slugify(text: str) -> str:
    text = (text or "").lower().strip()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "article"


class KbCategory(Model):
    _verbose_name = "Help Category"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    sequence = Integer(default=10, description="Sequence")
    description = Char(max_length=500, description="Description")
    icon = Char(max_length=100, default="bi-folder", description="Icon")


class KbArticle(Model):
    _verbose_name = "Help Article"
    _order_by = ["sequence ASC", "title ASC"]

    title = Char(max_length=255, required=True, index=True, description="Title")
    slug = Char(max_length=255, unique=True, index=True, description="URL Slug")
    category = ManyToOne(
        "KbCategory",
        related_name="articles",
        on_delete="SET NULL",
        description="Category",
    )
    summary = Text(description="Summary", hint="Shown in search results and listings.")
    content = Text(description="Content", hint="The article body (HTML allowed).")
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
            await self.update(helpful_yes=(self.helpful_yes or 0) + 1)
        else:
            await self.update(helpful_no=(self.helpful_no or 0) + 1)

    async def register_view(self):
        await self.update(view_count=(self.view_count or 0) + 1)

    async def search(cls, term, limit=10, published_only=True):
        """Title/summary/content match — powers both the public search page and the
        suggest-while-typing deflection API."""
        term = (term or "").strip()
        q = Q()
        if published_only:
            q = q & Q(is_published=True)
        if term:
            q = q & (Q(title__icontains=term) | Q(summary__icontains=term) | Q(content__icontains=term))
        return await cls.filter(q).order_by("sequence ASC", "title ASC").limit(limit).all()
