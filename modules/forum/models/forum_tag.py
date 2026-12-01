# SPDX-License-Identifier: Apache-2.0
import re

from fullfinity.engine.base import *

from ._format import slugify


class ForumTag(Model):
    """A label members put on topics, and a way to browse a forum by subject."""

    _verbose_name = "Forum Tag"
    _order_by = ["name ASC"]

    name = Char(max_length=100, required=True, index=True, unique=True, description="Name")
    slug = Char(
        max_length=100, unique=True, required=True, calculate="compute_slug", store=True, readonly=False,
        description="URL Slug",
    )
    color = Char(max_length=20, default="blue", description="Color")
    active = Boolean(default=True, description="Active")

    topic_count = Integer(
        description="Topics",
        aggregate=Count("topics", filter=Q(status="Published")),
        store=False,
    )

    @Model.validate("slug")
    async def validate_slug(self):
        if self.slug and not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", self.slug):
            raise UserError(t("Slug must contain only lowercase letters, numbers, and hyphens"))

    @Model.calculate("name")
    async def compute_slug(self):
        """The address starts from the name; once it has one, renaming never moves it."""
        for record in self:
            record.slug = record.slug or slugify(record.name)
