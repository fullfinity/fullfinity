# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures: products that vary by attributes, made the way a user makes them."""

import uuid

from fullfinity.engine.base import get_model


async def make_attribute(name, values, mode="Always"):
    attribute = await get_model("ProductAttribute").create(
        name=f"{name} {uuid.uuid4().hex[:4]}", display_type="Radio", default_create_variant=mode
    )
    Value = get_model("ProductAttributeValue")
    made = {}
    for value in values:
        made[value] = await Value.create(attribute=attribute, name=value)
    return attribute, made


async def make_product(name, attributes, **vals):
    """A product varying by each ``(attribute, [values])`` — linking a line's values builds its variants."""
    Product = get_model("Product")
    Line = get_model("ProductTemplateAttributeLine")
    product = await Product.create(name=f"{name} {uuid.uuid4().hex[:4]}", has_variants=True, **vals)
    for attribute, values in attributes:
        line = await Line.create(product=product, attribute=attribute)
        await line.update(value_ids=[["link", v.id] for v in values])
    return await Product.filter(id=product.id).first()


async def variant_with(product, *values):
    """The variant of ``product`` carrying exactly ``values``."""
    match, _v, _n = await product.find_variant([v.id for v in values])
    return match
