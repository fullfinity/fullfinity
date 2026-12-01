# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Which products planning is about — one answer for forecasting, the plan and its first run."""

from fullfinity.engine.Q import Q

# Products that hold stock, and kits: a kit is never stocked, but its demand is what its
# components are planned for. A service or a charge has nothing to stock, so it is neither
# forecast nor planned (it used to be both, and Create All ordered it). Written against a
# record with a `product_variant` — a sale line, a forecast, a reorder rule.
PLANNED_PRODUCTS = Q(product_variant__product__track_inventory=True) | Q(product_variant__product__is_kit=True)


def is_planned(product):
    """The same answer for a Product record in hand."""
    return bool(product and (product.track_inventory or product.is_kit))
