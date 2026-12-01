# SPDX-License-Identifier: Apache-2.0
"""Delivering a sale order must not damage the line's mirrored company.

`fetch_related` ends by copying non-stored `related_field` values down from their source
relation — a sale line's `company` from `order__company`. A record read from the database
carries its own relations as bare FK ids until something fetches them, and copying that id
verbatim wrote an integer over the Company the very same call had just resolved. The field
then read back as "not fetched" on an otherwise fully-fetched line, and re-fetching could
never repair it: the mirror runs at the END of every `fetch_related`, so each attempt
resolved the relation and then overwrote it again.

It surfaces here rather than in a unit test because a direct read of a sale line
auto-prefetches the mirror's own source path — the damage needs a line that arrives
through ANOTHER model's prefetch, which is exactly how COGS recognition reaches it when a
delivery is validated.

These two cover the delivery/COGS path end to end. The defect itself is pinned where it
is reproducible on demand — `sales/test_related_field_hydration.py`, which fails against
the unfixed mirror with the same RelationshipError this raised in production.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory -k mirrored_company
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestMirroredCompanySurvivesDelivery(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        StockLevel = get_model("StockLevel")
        Warehouse = get_model("Warehouse")

        self.company = await Company.filter().order_by("id ASC").first()
        self.warehouse = await Warehouse.create(
            name="Mirror WH", code="MIRW", company=self.company.id
        )
        self.warehouse = await Warehouse.filter(id=self.warehouse.id).bypass_cache().first()
        await self.warehouse.fetch_related("location_stock")

        self.product = await Product.create(name="Mirror Product", track_inventory=True)
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.warehouse.location_stock,
            quantity_change=100,
        )

        currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="Mirror PL", currency=currency
        )
        self.contact = await Contact.create(name="Mirror Customer")

    async def _confirmed_order(self, quantity=10):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="Mirror Line",
            product_variant=self.variant.id, quantity=quantity, unit_price=5.0,
        )
        order = await SaleOrder.filter(id=order.id).bypass_cache().first()
        await order.action_confirm()
        return order

    async def test_validating_a_delivery_keeps_the_mirrored_company_resolved(self):
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        order = await self._confirmed_order()
        shipment = await Transfer.filter(origin=order.name).first()
        self.assertIsNotNone(shipment, "confirming the order should raise a delivery")

        for line in await TransferLine.filter(transfer=shipment.id).order_by("id ASC").all():
            await line.update(done_qty=line.planned_qty)

        shipment = await Transfer.filter(id=shipment.id).first()
        # Validation drives COGS recognition, which reads the sale line's mirrored
        # company. A downgraded mirror raises RelationshipError from inside here.
        await shipment.with_ctx(skip_validate_wizard=True).action_validate()

        shipment = await Transfer.filter(id=shipment.id).first()
        self.assertEqual(shipment.state, "Done")

    async def test_the_mirrored_company_is_a_record_after_the_line_is_prefetched(self):
        """The documented contract, on a line reached through another model's prefetch."""
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")

        order = await self._confirmed_order()
        shipment = await Transfer.filter(origin=order.name).first()

        # How COGS recognition gets there: through the transfer's lines.
        await shipment.fetch_related("lines", "lines__sale_line")
        sale_line = next(
            (tl.sale_line for tl in (shipment.lines or []) if tl.sale_line), None
        )
        self.assertIsNotNone(sale_line, "the shipment's lines should carry the sale line")

        line = await SaleOrderLine.filter(id=sale_line.id).first()
        await line.fetch_related(
            "company", "order",
            "product_variant", "product_variant__product",
            "product_variant__product__category",
        )

        self.assertEqual(
            line.company.id, self.company.id,
            "a relational leaf must resolve to the related record, not a bare id",
        )
