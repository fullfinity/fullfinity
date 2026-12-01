# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._helpers import slugify


class BlogCategory(Model):
    _verbose_name = "Blog Category"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, index=True, description="Category Name", translate=True)
    slug = Char(max_length=255, unique=True, required=True, calculate="compute_slug", store=True, readonly=False, description="URL Slug")
    description = Text(description="Description", translate=True)
    sequence = Integer(default=10, description="Display Order")
    active = Boolean(default=True, description="Active")

    post_count = Integer(
        description="Post Count",
        aggregate=Count("posts", filter=Q(status="Published")),
        store=False,
    )

    async def action_view_posts(self):
        """Drill from the category's smart button to its blog posts."""
        return await get_action(identifier="blog_post_action", global_filter=f"Q(category={self.id})")

    @Model.validate("slug")
    async def validate_slug(self):
        if self.slug:
            import re

            if not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", self.slug):
                raise UserError("Slug must contain only lowercase letters, numbers, and hyphens")

    @Model.calculate("name")
    async def compute_slug(self):
        """The address starts from the name; once it has one, renaming never moves it."""
        for record in self:
            record.slug = record.slug or slugify(record.name)
