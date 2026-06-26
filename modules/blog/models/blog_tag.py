from fullfinity.engine.base import *


class BlogTag(Model):
    _verbose_name = "Blog Tag"
    _order_by = ["name ASC"]

    name = Char(max_length=100, required=True, index=True, description="Tag Name")
    slug = Char(max_length=100, unique=True, required=True, description="URL Slug")
    color = Char(max_length=20, default="blue", description="Badge Color")

    @Model.validate("slug")
    async def validate_slug(self):
        if self.slug:
            import re

            if not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", self.slug):
                raise UserError("Slug must contain only lowercase letters, numbers, and hyphens")

    @Model.ui_effect("name")
    async def on_name_change(self):
        if self.name and not self.slug:
            import re

            self.slug = re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")
