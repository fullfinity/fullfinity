# SPDX-License-Identifier: Apache-2.0
"""A required `unique=True` scalar takes a derived value on clone, not a verbatim copy.

Course.slug is `unique=True, required=True` with no default, so a copy can satisfy neither
option: copying the value raises IntegrityError, and dropping it fails the required check.
clone() derives a free value instead.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestCourseCloneUniqueSlug(TestCase):
    async def test_required_unique_slug_is_derived(self):
        Course = get_model("Course")

        course = await Course.create(title="Clone Unique Course", slug="clone-unique-course")
        clone = await course.clone()

        self.assertNotEqual(clone.slug, course.slug, "unique slug was copied verbatim")
        self.assertTrue(clone.slug, "required unique slug came back empty")
        self.assertTrue(
            clone.slug.startswith("clone-unique-course"),
            f"derived slug should build on the original, got {clone.slug!r}",
        )

    async def test_repeated_clones_keep_finding_free_values(self):
        """The second copy can't reuse the first copy's derived slug."""
        Course = get_model("Course")

        course = await Course.create(title="Repeat Clone Course", slug="repeat-clone-course")
        first = await course.clone()
        second = await course.clone()

        self.assertEqual(len({course.slug, first.slug, second.slug}), 3, "derived slugs collided")
