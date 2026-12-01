# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._helpers import slugify

CONTENT_TYPES = ["Web Page", "Video", "PDF", "Slides", "Quiz", "Resource"]
VIDEO_PROVIDERS = ["YouTube", "Vimeo"]
# The course pages addressed beside its lessons (`/courses/<course>/<slug>`).
RESERVED_LESSON_SLUGS = frozenset({"final-exam", "enroll", "start"})

# Which signal from the learner's browser completes a lesson of each type — the ONE answer
# the lesson routes and the lesson page read. "Marked": the learner reads it and says so.
# "Watched": the video player reports watch progress. A Quiz is deliberately absent: the
# browser can never complete it — only passing its survey does (survey_bridge), otherwise
# "mark complete" would satisfy the passing policy without the quiz ever being taken.
_CLIENT_COMPLETION = {
    "Web Page": "Marked",
    "PDF": "Marked",
    "Slides": "Marked",
    "Resource": "Marked",
    "Video": "Watched",
}


class Lesson(Model):
    """A single learning unit inside a course section.

    The ``content_type`` picks the player: a *Web Page* is authored with the
    website page builder (its blocks attach via ``WebPageLayout``), a *Video* is an
    embedded YouTube/Vimeo player with watch-progress tracking, *PDF*/*Slides*/
    *Resource* serve a downloadable document, and a *Quiz* embeds a ``Survey``.
    """

    _verbose_name = "Lesson"
    _name_field = "title"
    _order_by = ["sequence ASC", "id ASC"]
    _track = True
    _collaborate = True

    section = ManyToOne("CourseSection", related_name="lessons", on_delete="CASCADE", required=True, description="Section", filter="Q(course=course)")
    course = ManyToOne("Course", related_name="lessons", on_delete="CASCADE", required=True, description="Course")
    title = Char(max_length=255, required=True, description="Title")
    slug = Char(max_length=255, calculate="compute_slug", store=True, readonly=False, description="URL Slug")
    sequence = Integer(default=10, description="Sequence")

    content_type = Selection(choices=CONTENT_TYPES, default="Web Page", required=True, description="Content Type")
    duration_minutes = Integer(default=0, description="Duration (min)")
    is_preview = Boolean(
        default=False, description="Free Preview",
        hint="Viewable without enrolling (a taster for Enrolled-only courses).",
    )
    is_required = Boolean(
        default=True, description="Required",
        hint="Must be completed for the course to count as finished.",
    )

    # Video (embed-only): YouTube / Vimeo
    video_provider = Selection(choices=VIDEO_PROVIDERS, default="YouTube", description="Video Provider")
    video_url = Char(url=True, max_length=512, description="Video URL", hint="YouTube or Vimeo watch/share URL.")

    # PDF / Slides / Resource
    # Private: a restricted course's documents are its content. The lesson page checks access
    # and hands out a signed URL; a public attachment is served to anyone naming its id.
    document = File(description="Document", hint="PDF, slides or downloadable resource.")

    # Quiz
    quiz = ManyToOne(
        "Survey", related_name="quiz_lessons", on_delete="SET NULL",
        description="Quiz", hint="A graded survey the learner must pass to complete this lesson.",
        filter="Q(is_quiz=True)",
    )

    progress = OneToMany(related_model="LessonProgress", related_name="lesson", description="Progress")

    async def create(cls, records):
        for record in records:
            # Denormalize course from the section for cheap course-scoped queries/routing.
            if not record.get("course") and record.get("section"):
                CourseSection = get_model("CourseSection")
                section = await CourseSection.filter(id=record["section"]).first()
                if section:
                    record["course"] = section.course_id
        return await super().create(records)

    @Model.validate("slug")
    async def validate_reserved_slug(self):
        # The course's own pages live beside its lessons in the address, and a lesson with one
        # of their names would be unreachable — routed to the course page instead, silently.
        if self.slug in RESERVED_LESSON_SLUGS:
            raise ValidationError(t("A lesson's URL slug cannot be \"{slug}\".", slug=self.slug))

    @Model.calculate("title")
    async def compute_slug(self):
        """The address starts from the title; once it has one, renaming never moves it."""
        for lesson in self:
            lesson.slug = lesson.slug or slugify(lesson.title) or None

    def learner_may_mark_complete(self):
        """Whether the learner's own "Mark as Complete" completes this lesson."""
        return _CLIENT_COMPLETION.get(self.content_type) == "Marked"

    def reports_watch_progress(self):
        """Whether the learner's player reports watch progress (and completes it at ~95%)."""
        return _CLIENT_COMPLETION.get(self.content_type) == "Watched"

    async def action_open_page_builder(self):
        """Edit a Web Page lesson's body in the shared website page builder."""
        return {"type": "url", "url": f"/app/website/page-builder/lesson/{self.id}", "target": "self"}

    # === Page builder contract (see WebsiteBuilderContentType) ===

    @Model.client_callable
    async def builder_payload(self):
        """Everything the page builder needs to open this lesson.

        A lesson isn't scoped to one website the way a page or a post is — the public
        catalog renders on the default site — so that is where its chrome and theme come
        from, matching what ``WebPageLayoutLesson._resolve_website`` renders it against.
        """
        await self.fetch_related("course")
        course_slug = self.course.slug if self.course else ""

        Website = get_model("Website")
        website = (
            await Website.filter(is_default=True).first() or await Website.filter().order_by("id ASC").first()
        )

        return {
            "id": self.id,
            "name": self.title,
            "slug": self.slug or "",
            "website": (
                {"id": website.id, "identifier": website.identifier, "name": website.name} if website else None
            ),
            "preview_path": (
                f"/courses/{course_slug}/{self.slug}" if course_slug and self.slug else "/courses"
            ),
            "sections_owner": {"field": "lesson", "id": self.id},
            # A lesson is published with its course, not on its own.
            "publish": {"kind": "none"},
            "seo": None,
            "labels": {"name": t("Title"), "slug_placeholder": "my-lesson"},
        }

    @Model.client_callable
    async def builder_resolve(cls, website_id, path):
        """The lesson at /courses/<course>/<lesson>, or None.

        A lesson is not scoped to one website (the catalog renders on the default site), so
        the website is not part of the match — the course and lesson slugs are.
        """
        parts = [p for p in (path or "").split("?")[0].split("#")[0].strip("/").split("/") if p]
        if len(parts) != 3 or parts[0] != "courses":
            return None
        lesson = await cls.filter(course__slug__eq=parts[1], slug__eq=parts[2]).first()
        return {"id": lesson.id} if lesson else None

    @Model.client_callable
    async def builder_save_settings(self, values):
        """Write the builder's settings panel back onto this lesson."""
        await self.update(title=values.get("name"), slug=values.get("slug") or "")
        return {"ok": True}
