# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductPos(Model):
    """POS channel settings on the product template.

    Mirrors how ecommerce adds `website_published`: a product being sellable
    (`sale_allowed`) is channel-agnostic, so each channel gets its own opt-out.
    `available_in_pos` defaults on — a physical shop's sellable catalog appears on
    the register with no extra step — and is unchecked to keep something (a service,
    a bulk-only line, an online exclusive) off the till grid. `pos_category`, when
    set, overrides the internal category for grid grouping; left blank, the grid
    falls back to the internal `category` (see `PosRegister.ui_bootstrap`).
    """

    __inherit__ = "Product"

    available_in_pos = Boolean(
        default=True,
        description="Available in POS",
        hint="Show this product on the point-of-sale register grid.",
    )
    pos_category = ManyToOne(
        "PosCategory",
        related_name="products",
        description="POS Category",
        on_delete="SET NULL",
        hint="Overrides the internal category for grouping on the register grid. "
        "Leave blank to group by the product's category.",
    )


class ProductVariantPos(Model):
    """The product's POS settings, editable from the variant form.

    The register sells VARIANTS, so the form a user opens from a receipt line (or from the
    catalog) has to answer "why is this on/off the grid, and where does it group?". Writable
    related_field — the settings belong to the product, so every variant of it moves together.
    """

    __inherit__ = "ProductVariant"

    available_in_pos = Boolean(
        default=True,
        description="Available in POS",
        hint="Show this product on the point-of-sale register grid. Shared by every variant.",
        related_field="product__available_in_pos",
        store=False,
        readonly=False,
    )
    pos_category = ManyToOne(
        "PosCategory",
        related_name="product_variants",
        description="POS Category",
        on_delete="SET NULL",
        hint="Overrides the internal category for grouping on the register grid. "
        "Leave blank to group by the product's category. Shared by every variant.",
        related_field="product__pos_category",
        store=False,
        readonly=False,
    )
