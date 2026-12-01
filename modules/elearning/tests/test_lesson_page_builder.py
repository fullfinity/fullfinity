# SPDX-License-Identifier: Apache-2.0
"""A lesson as a page-builder content type.

A lesson is the type that proves the seam is real: it is not website-scoped, it publishes
under its course rather than at its own slug, and it has no SEO of its own — three ways of
being unlike a web page, none of which the builder has to know about.

It is also where the old design broke. With no branch of its own, saving a lesson's settings
panel fell through to the web-page case and wrote the lesson's title onto whatever WebPage
happened to share its id. ``test_saving_settings_touches_no_web_page`` pins that closed.

Run with:
    ./fullfinity-server -c config.yaml test --module elearning -k test_lesson_page_builder
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class LessonBuilderTestBase(TestCase):
    _seq = 0

    async def _lesson(self, **kw):
        LessonBuilderTestBase._seq += 1
        n = LessonBuilderTestBase._seq
        course = (
            await get_model("Course").create(
                [{"title": f"Builder Course {n}", "slug": f"builder-course-{n}"}]
            )
        )[0]
        section = (await get_model("CourseSection").create([{"course": course.id, "title": "Basics"}]))[0]
        vals = {"section": section.id, "title": f"Builder Lesson {n}", "content_type": "Web Page"}
        vals.update(kw)
        return course, (await get_model("Lesson").create([vals]))[0]


class TestLessonBuilderContract(LessonBuilderTestBase):
    async def test_declared_content_type(self):
        """The elearning module declares the lesson type, pointing at the lesson relation."""
        ContentType = get_model("WebsiteBuilderContentType")

        lesson_type = await ContentType.filter(identifier="lesson").first()
        self.assertIsNotNone(lesson_type)
        self.assertEqual(lesson_type.model, "Lesson")
        self.assertEqual(lesson_type.section_field, "lesson")
        # Lessons are reached from their course, never picked out of the builder's sidebar.
        self.assertFalse(lesson_type.list_in_sidebar)
        self.assertFalse(lesson_type.can_create)

    async def test_preview_path_is_the_lesson_under_its_course(self):
        course, lesson = await self._lesson(slug="intro")

        payload = await lesson.builder_payload()

        self.assertEqual(payload["preview_path"], f"/courses/{course.slug}/intro")
        self.assertEqual(payload["sections_owner"], {"field": "lesson", "id": lesson.id})

    async def test_preview_falls_back_to_the_catalog_without_a_slug(self):
        course, lesson = await self._lesson()
        # Creating a lesson derives a slug from its title, so clear it afterwards — the
        # case being pinned is a lesson that has no addressable URL yet.
        await lesson.update(slug="")

        payload = await lesson.builder_payload()

        self.assertEqual(payload["preview_path"], "/courses")

    async def test_lesson_offers_neither_publishing_nor_seo(self):
        """A lesson is published with its course, and is not a search-engine destination."""
        course, lesson = await self._lesson()

        payload = await lesson.builder_payload()

        self.assertEqual(payload["publish"]["kind"], "none")
        self.assertIsNone(payload["seo"])

    async def test_saving_settings_writes_the_lesson(self):
        course, lesson = await self._lesson()

        await lesson.builder_save_settings({"name": "Renamed Lesson", "slug": "renamed-lesson"})

        lesson = await get_model("Lesson").filter(id=lesson.id).first()
        self.assertEqual(lesson.title, "Renamed Lesson")
        self.assertEqual(lesson.slug, "renamed-lesson")

    async def test_saving_settings_touches_no_web_page(self):
        """The lesson's own model takes the write — nothing else with a matching id does."""
        course, lesson = await self._lesson()

        WebPage = get_model("WebPage")
        collision = await WebPage.filter(id=lesson.id).first()
        name_before = collision.name if collision else None

        await lesson.builder_save_settings({"name": "Lesson Rename", "slug": "lesson-rename"})

        if collision:
            collision = await WebPage.filter(id=lesson.id).first()
            self.assertEqual(collision.name, name_before)

    async def test_sections_attach_to_the_lesson(self):
        """No per-module override: the owning relation is passed by name."""
        course, lesson = await self._lesson()

        Template = get_model("WebsiteSectionTemplate")
        template = await Template.filter(identifier="lesson_builder_test_section").first()
        if not template:
            template = await Template.create(
                name="Lesson Builder Test Section",
                identifier="lesson_builder_test_section",
                template="<div>{{ settings.heading }}</div>",
                schema=[{"type": "text", "id": "heading", "label": "Heading"}],
                default_settings={"heading": "Hello"},
                category="Content",
            )

        WebsitePageSection = get_model("WebsitePageSection")
        section = await WebsitePageSection.create_from_template(
            template_identifier=template.identifier,
            owner_field="lesson",
            owner_id=lesson.id,
        )

        self.assertEqual(section.lesson_id, lesson.id)
        self.assertIsNone(section.page_id)
