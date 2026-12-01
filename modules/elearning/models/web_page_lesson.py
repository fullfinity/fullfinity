# SPDX-License-Identifier: Apache-2.0
"""Attach website page-builder sections to a Lesson.

Mirrors the blog module's ``WebPageLayoutBlog``: a Web-Page lesson's body is an
ordered list of section instances (blocks), authored in the shared page builder
and rendered on the public course site. Unlike a blog post, a course/lesson is
not scoped to one website — the public catalog renders on the default website —
so ``_resolve_website`` falls back to the default site.
"""

from fullfinity.engine.base import *


class WebPageLayoutLesson(Model):
    __inherit__ = "WebPageLayout"

    # A section belongs to exactly one of page / blog_post / lesson.
    lesson = ManyToOne(
        "Lesson", related_name="sections", on_delete="CASCADE",
        description="Lesson (if section belongs to a lesson)",
    )

    async def _resolve_website(self):
        website = await super()._resolve_website()
        if website:
            return website
        await self.fetch_related("lesson")
        if self.lesson:
            Website = get_model("Website")
            return (
                await Website.filter(is_default=True).first()
                or await Website.filter().order_by("id ASC").first()
            )
        return None

    # Attaching a section to a lesson needs no override: the base create_from_template takes
    # the owning relation by name (owner_field="lesson"), which is exactly what this module's
    # content type declares as its section_field.
