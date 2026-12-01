# SPDX-License-Identifier: Apache-2.0
"""Link a sellable Product to a Course, so buying the product enrols the buyer."""

from fullfinity.engine.base import *


class ProductElearning(Model):
    __inherit__ = "Product"

    course = ManyToOne(
        "Course", related_name="products", on_delete="SET NULL",
        description="Grants Access To Course",
        hint="Confirming an order for this product enrolls the customer in this course.",
        filter="Q(state='Published')",
    )


class ProductVariantElearning(Model):
    """The course link, editable from the variant form — the form an order line reaches.

    Writable related_field: the link belongs to the product, so every variant of it grants
    the same course.
    """

    __inherit__ = "ProductVariant"

    course = ManyToOne(
        "Course", related_name="product_variants", on_delete="SET NULL",
        description="Grants Access To Course",
        hint="Confirming an order for this product enrolls the customer in this course. "
             "Shared by every variant.",
        related_field="product__course",
        store=False,
        readonly=False,
        filter="Q(state='Published')",
    )
