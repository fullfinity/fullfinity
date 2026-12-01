# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._helpers import slugify


class CourseCategory(Model):
    """A grouping for the public catalog (e.g. "Onboarding", "Certification")."""

    _verbose_name = "Course Category"
    _name_field = "name"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    # Required: the catalog links every category by its slug, and a blank one rendered as
    # /courses/category/None. Required also lets a duplicate take a free "-copy" address —
    # an optional unique value is dropped on a copy and would derive the original's back.
    slug = Char(
        max_length=255, unique=True, required=True, calculate="compute_slug", store=True, readonly=False,
        description="URL Slug",
    )
    description = Text(description="Description")
    sequence = Integer(default=10, description="Sequence")

    courses = OneToMany(related_model="Course", related_name="category", description="Courses")

    @Model.calculate("name")
    async def compute_slug(self):
        """The address starts from the name; once it has one, renaming never moves it."""
        for record in self:
            record.slug = record.slug or slugify(record.name)


class CourseTag(Model):
    """A free-form label on a course (surfaced as filterable chips in the catalog)."""

    _verbose_name = "Course Tag"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    color = Char(max_length=32, description="Color")

    courses = ManyToMany(
        "Course", through="CourseCourseTag", related_name="tags", description="Courses",
    )


class CourseCourseTag(Model):
    """M2M through table for Course <-> CourseTag."""

    _verbose_name = "Course Tag Link"

    course = ManyToOne("Course", related_name="course_tag_links", on_delete="CASCADE", required=True)
    tag = ManyToOne("CourseTag", related_name="tag_course_links", on_delete="CASCADE", required=True)
