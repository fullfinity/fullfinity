# SPDX-License-Identifier: Apache-2.0
"""Adding a packaging line must produce a payload the framework can actually send.

`serialize()` returning something is not the same as the response encoder accepting it. A
columnar cursor is neither a dict nor an object with `__dict__`, so FastAPI fails on it
twice — `dict(obj)` iterates field NAMES and `vars(obj)` finds no `__dict__` — and the
request dies with "dictionary update sequence element #0 has length 1; 2 is required",
naming nothing. A Model instance had a `__dict__`, so this shape used to slip through.

Driven the way the endpoint drives it (`new()` with the row's client key, then serialize
over the fetched fields), because the defect is in the seam between those two steps and
neither one alone shows it.

Run: ./fullfinity-server -c config.yaml test --module inventory -k packaging_line_payload
"""

from fastapi.encoders import jsonable_encoder

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import serialize


class PackagingLinePayloadTest(TestCase):
    async def _product(self):
        product = await get_model("Product").filter().first()
        if product is None:
            self.skipTest("no product available to hang a packaging line on")
        return product

    async def test_a_new_packaging_line_serializes_into_something_sendable(self):
        product = await self._product()
        Packaging = get_model("ProductPackaging")

        # The endpoint's own shape: the client's row key, init_mode, no view fields.
        instance = await Packaging.new({"id": -1, "product": product.id}, True)
        payload = await serialize(instance, list(instance._fetched_fields))
        jsonable_encoder(payload)

    async def test_the_same_line_with_view_fields_is_sendable(self):
        """What the grid actually asks for: the column keys, including the paths that
        `precision="uom__rounding"` and `suffix_field="uom"` pull in."""
        product = await self._product()
        Packaging = get_model("ProductPackaging")

        instance = await Packaging.new({"id": -1, "product": product.id}, True)
        payload = await serialize(
            instance,
            ["name", "qty", "uom", "barcode", "product", "product_variant",
             "package_type", "sequence", "product_has_variants"],
        )
        jsonable_encoder(payload)

    async def test_a_saved_packaging_line_is_sendable(self):
        product = await self._product()
        Packaging = get_model("ProductPackaging")
        record = (await Packaging.create(name="Box of 12", product=product.id, qty=12.0))[0]

        fresh = await Packaging.filter(id=record.id).first()
        payload = await serialize(fresh, list(fresh._fetched_fields))
        jsonable_encoder(payload)


class PackagingLineEndpointTest(TestCase):
    """The ENDPOINT, not a piece of it.

    Serializing a record by hand skips everything the route does around it — the context
    the client sends, the init_mode field selection, the response encoding. The defect was
    in that surrounding work, so a test of the middle step passed while the request failed.
    """

    class _Request:
        """Just enough of a Request for the handler: it only reads the JSON body."""

        def __init__(self, payload):
            self._payload = payload

        async def json(self):
            return self._payload

    async def _product(self):
        product = await get_model("Product").filter().first()
        if product is None:
            self.skipTest("no product available to hang a packaging line on")
        return product

    async def test_adding_a_line_returns_something_the_framework_can_send(self):
        from fastapi.encoders import jsonable_encoder
        from fullfinity.engine.api.api import perform_ui_effect

        product = await self._product()
        # Shaped the way the grid posts it: the client's negative row key, the parent's
        # values echoed into ctx as `default_*`, and the column keys as view fields.
        request = self._Request({
            "id": -1,
            "field_name": None,
            "init_mode": True,
            "vals": {"product": product.id},
            "ctx": {"default_product": product.id},
            "fields": ["name", "qty", "uom", "barcode", "product",
                       "product_variant", "package_type", "sequence"],
        })
        result = await perform_ui_effect(request, "ProductPackaging")
        jsonable_encoder(result)

    async def test_the_same_for_a_variant_line(self):
        """The variant grid posts the variant as its parent instead."""
        from fastapi.encoders import jsonable_encoder
        from fullfinity.engine.api.api import perform_ui_effect

        variant = await get_model("ProductVariant").filter().first()
        if variant is None:
            self.skipTest("no product variant available")
        request = self._Request({
            "id": -1,
            "field_name": None,
            "init_mode": True,
            "vals": {"product_variant": variant.id, "product": variant.product_id},
            "ctx": {"default_product_variant": variant.id},
            "fields": ["name", "qty", "uom", "barcode", "product", "product_variant"],
        })
        result = await perform_ui_effect(request, "ProductPackaging")
        jsonable_encoder(result)
