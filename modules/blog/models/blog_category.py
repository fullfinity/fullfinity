from fullfinity.engine.base import *


class BlogCategory(Model):
    _verbose_name = "Blog Category"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, index=True, description="Category Name")
    slug = Char(max_length=255, unique=True, required=True, description="URL Slug")
    description = Text(description="Description")
    sequence = Integer(default=10, description="Display Order")
    active = Boolean(default=True, description="Active")

    # Computed field
    post_count = Integer(description="Post Count", calculate="calculate_post_count", store=False)

    @Model.calculate("posts")
    async def calculate_post_count(self):
        """Get published post count using efficient COUNT query."""
        for record in self:
            if record.id:
                BlogPost = get_model("BlogPost")
                record.post_count = await BlogPost.filter(category__id__eq=record.id, status="Published").count()
            else:
                record.post_count = 0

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
