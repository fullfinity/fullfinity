# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductCategory(Model):
    _verbose_name = "Product Category"
    # Display categories by their parent-qualified path ("Phones / Accessories")
    # everywhere a node is shown (combos, filter chips) so same-named nodes at
    # different levels stay distinguishable.
    _name_field = "complete_name"

    # Opt into the hierarchy primitive: the metaclass auto-injects an indexed,
    # auto-maintained `parent_path` (id-based materialised path) plus a cycle
    # guard on this field. Descendant filtering is then
    # Q(category__parent_path__startswith=<node>.parent_path), or child_of(...).
    _parent_field = "parent"

    name = Char(max_length=255, description="Category Name", required=True, translate=True)
    active = Boolean(default=True, description="Active")
    parent = ManyToOne(
        "ProductCategory",
        related_name="child_categories",
        description="Parent Category",
        on_delete="SET NULL",
    )
    # Human-readable, parent-qualified name (e.g. "Phones / Accessories"). Used as
    # the display name and wherever a node appears outside the tree (filter chips),
    # so same-named nodes at different levels stay distinguishable. Maintained via
    # the calculate cascade — re-propagates to children when a parent is renamed
    # or reparented.
    complete_name = Char(
        max_length=1024,
        calculate="compute_complete_name",
        store=True,
        description="Full Name",
    )

    @Model.calculate("name", "parent", "parent__complete_name")
    async def compute_complete_name(self):
        for record in self:
            if record.parent:
                parent_name = record.parent.complete_name or record.parent.name or ""
                record.complete_name = f"{parent_name} / {record.name}" if parent_name else record.name
            else:
                record.complete_name = record.name or ""
