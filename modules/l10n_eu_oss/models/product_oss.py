# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from .eu_vat_rate import EU_VAT_CATEGORIES


class ProductOss(Model):
    """What the One-Stop Shop needs to know about a product to charge an EU consumer."""

    __inherit__ = "Product"

    eu_vat_category = Selection(
        choices=EU_VAT_CATEGORIES,
        default="Standard",
        description="EU VAT Category",
        hint="Which reduced rate, if any, each EU country charges this product. A country that "
        "treats this product differently from its category is recorded under EU VAT Product "
        "Exceptions.",
    )
    electronic_service = Boolean(
        default=False,
        description="Supplied Electronically",
        hint="A telecom, broadcasting or electronically supplied service — streaming, software, "
        "e-books, online courses. Taxed where the consumer lives; other services sold to "
        "consumers are taxed where your business is.",
    )


class ProductVariantOss(Model):
    __inherit__ = "ProductVariant"

    eu_vat_category = Selection(
        choices=EU_VAT_CATEGORIES,
        description="EU VAT Category",
        hint="Shared by every variant of the product.",
        related_field="product__eu_vat_category",
        store=False,
        readonly=False,
    )
    electronic_service = Boolean(
        description="Supplied Electronically",
        hint="Shared by every variant of the product.",
        related_field="product__electronic_service",
        store=False,
        readonly=False,
    )
