# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductCustoms(Model):
    """Where a product was made — the second fact (after its HS code, which the product
    module already owns) that a customs declaration needs for every line.

    Declared here, by the module that declares goods to customs, rather than on the
    product itself: nothing else reads it. Blank is a real state — a product never sent
    across a border needs neither — and a cross-border label refuses, naming the product,
    until it is set. Never defaulted to the warehouse's country: where goods ship FROM is
    not where they were made, and a wrong origin is a false customs statement.
    """

    __inherit__ = "Product"

    origin_country = ManyToOne(
        "Country",
        related_name="products_of_origin",
        description="Country of Origin",
        hint="Where the goods were manufactured, produced or grown. Declared to customs on "
             "every cross-border shipment, together with the HS code.",
        on_delete="SET NULL",
    )


class ProductVariantCustoms(Model):
    """The variant form is the one a delivery line reaches, so the origin is editable there
    too — written through to the product, which every variant of it shares."""

    __inherit__ = "ProductVariant"

    origin_country = ManyToOne(
        "Country",
        related_name="product_variants_of_origin",
        description="Country of Origin",
        hint="Where the goods were manufactured, produced or grown — shared by every variant "
             "of the product.",
        related_field="product__origin_country",
        store=False,
        readonly=False,
        on_delete="SET NULL",
    )
