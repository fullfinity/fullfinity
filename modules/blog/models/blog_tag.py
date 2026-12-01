# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._helpers import slugify


class BlogTag(Model):
    _verbose_name = "Blog Tag"
    _order_by = ["name ASC"]

    name = Char(max_length=100, required=True, index=True, description="Tag Name", translate=True)
    slug = Char(max_length=100, unique=True, required=True, calculate="compute_slug", store=True, readonly=False, description="URL Slug")
    color = Char(max_length=20, default="blue", description="Badge Color")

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
