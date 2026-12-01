# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PosCategory(Model):
    """A grouping used only to lay out the register grid.

    Deliberately separate from the internal `ProductCategory` (an accounting /
    inventory taxonomy): the touch grid wants a small set of cashier-friendly
    buttons ("Drinks", "Bakery") ordered for speed, which is a different concern
    from how a product is classified for costing and stock. A product with no POS
    category falls back to its internal category on the grid (see
    `PosRegister.ui_bootstrap`), so this is opt-in — a shop gets a working grid
    with zero setup and only reaches for POS categories to re-lay-out the grid.
    """

    _verbose_name = "POS Category"
    _name_field = "name"
    _parent_field = "parent"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Category Name")
    sequence = Integer(default=10, description="Display Order")
    active = Boolean(default=True, description="Active")
    parent = ManyToOne(
        "PosCategory",
        related_name="children",
        description="Parent Category",
        on_delete="SET NULL",
    )
    product_count = Integer(
        description="Product Count",
        aggregate=Count("products"),
        store=False,
    )
