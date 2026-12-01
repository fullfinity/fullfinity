# SPDX-License-Identifier: Apache-2.0
"""A course, a lesson and a catalog category take their address from their name on EVERY path.

The slug used to be filled only by a form effect (and, for courses and lessons, a copy of it in
`create`), so a category created through the API, an import or an assistant had no address and
its catalog link read `/courses/category/None`. It is now an editable stored compute: derived
when the caller is silent, kept when the caller gives one, and never moved by a rename.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSlugDerivation(TestCase):
    async def test_course_slug_from_title(self):
        Course = get_model("Course")
        course = (await Course.create(title="Derived Course Address"))[0]
        self.assertEqual(course.slug, "derived-course-address")

        given = (await Course.create(title="Given Course Address", slug="my-course"))[0]
        self.assertEqual(given.slug, "my-course")

        await course.update(title="Derived Course Address, Renamed")
        fresh = await Course.filter(id=course.id).first()
        self.assertEqual(fresh.slug, "derived-course-address", "a rename moved the course's URL")

    async def test_course_slug_on_the_form(self):
        on_form = await get_model("Course").new({"title": "Form Course"})
        on_form, _changed = await on_form.trigger_ui_effects("title")
        self.assertEqual(on_form.slug, "form-course")

    async def test_lesson_slug_from_title(self):
        course = (await get_model("Course").create(title="Lesson Slug Course"))[0]
        section = (await get_model("CourseSection").create(course=course.id, title="Basics"))[0]
        Lesson = get_model("Lesson")
        lesson = (await Lesson.create(section=section.id, title="First Steps"))[0]
        self.assertEqual(lesson.slug, "first-steps")

        given = (await Lesson.create(section=section.id, title="Second Steps", slug="two"))[0]
        self.assertEqual(given.slug, "two")

        on_form = await Lesson.new({"section": section.id, "course": course.id, "title": "Third Steps"})
        on_form, _changed = await on_form.trigger_ui_effects("title")
        self.assertEqual(on_form.slug, "third-steps")

    async def test_category_slug_from_name(self):
        CourseCategory = get_model("CourseCategory")
        category = (await CourseCategory.create(name="Derived Category"))[0]
        self.assertEqual(category.slug, "derived-category")

        on_form = await CourseCategory.new({"name": "Form Category"})
        on_form, _changed = await on_form.trigger_ui_effects("name")
        self.assertEqual(on_form.slug, "form-category")

    async def test_a_duplicated_category_does_not_collide(self):
        """A copy must not derive the original's address back from the same name."""
        CourseCategory = get_model("CourseCategory")
        category = (await CourseCategory.create(name="Copied Category"))[0]
        copy = await category.clone()
        self.assertEqual(copy.slug, "copied-category-copy")
