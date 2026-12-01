# SPDX-License-Identifier: Apache-2.0
"""
Tests for the Incoming / Outgoing link buttons on the product and variant forms.

The count and the list behind it are two separate queries, and they have to agree:
a button that reads "5" and opens an empty list is worse than no button at all.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k "test_product_flow_links"
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ProductFlowLinksTestBase(TestCase):
    """A tracked product plus the warehouse/type fixtures the transfers need."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Location = get_model("Location")
        Product = get_model("Product")
        TransferType = get_model("TransferType")
        Warehouse = get_model("Warehouse")

        cls.warehouse = await Warehouse.filter().first()
        if cls.warehouse:
            await cls.warehouse.fetch_related("location_stock", "location_output", "location_input")
            cls.stock_location = cls.warehouse.location_stock
            cls.output_location = cls.warehouse.location_output or cls.stock_location
            cls.input_location = cls.warehouse.location_input or cls.stock_location
        else:
            cls.stock_location = cls.output_location = cls.input_location = None

        cls.supplier_location = await Location.filter(location_type__eq="Supplier").first()
        cls.customer_location = await Location.filter(location_type__eq="Customer").first()
        cls.receipt_type = await TransferType.filter(move_type__eq="Receipt").first()
        cls.delivery_type = await TransferType.filter(move_type__eq="Delivery").first()

        cls.product = await Product.create(name="Flow Links Test Product", track_inventory=True)
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    def _require_fixtures(self):
        if not (self.warehouse and self.receipt_type and self.delivery_type and self.variant):
            self.skipTest("missing warehouse/transfer type/variant fixture")

    async def _transfer_with_plan(self, transfer_type, source, dest, quantity=5.0, confirm=False):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        transfer = await Transfer.create(
            transfer_type=transfer_type.id,
            warehouse=self.warehouse.id,
            source_location=source.id,
            dest_location=dest.id,
        )
        await TransferPlan.create(
            transfer=transfer.id,
            product_variant=self.variant.id,
            quantity=quantity,
        )
        if confirm:
            await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    async def _reread_product(self):
        return await get_model("Product").filter(id=self.product.id).first()

    async def _reread_variant(self):
        return await get_model("ProductVariant").filter(id=self.variant.id).first()


class TestIncomingLink(ProductFlowLinksTestBase):
    """The Incoming count and the list it opens describe the same transfers."""

    async def test_draft_receipt_is_counted_and_listed(self):
        self._require_fixtures()
        transfer = await self._transfer_with_plan(
            self.receipt_type, self.supplier_location, self.input_location
        )

        product = await self._reread_product()
        self.assertGreater(product.qty_incoming, 0, "a draft receipt is pending incoming stock")

        action = await product.action_view_incoming()
        self.assertIn(str(transfer.id), action.get("global_filter") or "")

    async def test_confirmed_receipt_is_counted_and_listed(self):
        self._require_fixtures()
        transfer = await self._transfer_with_plan(
            self.receipt_type, self.supplier_location, self.input_location, confirm=True
        )

        product = await self._reread_product()
        self.assertGreater(product.qty_incoming, 0)

        action = await product.action_view_incoming()
        self.assertIn(str(transfer.id), action.get("global_filter") or "")


class TestOutgoingLink(ProductFlowLinksTestBase):
    """The Outgoing count and the list it opens describe the same transfers."""

    async def test_draft_delivery_is_counted_and_listed(self):
        self._require_fixtures()
        transfer = await self._transfer_with_plan(
            self.delivery_type, self.stock_location, self.output_location
        )

        product = await self._reread_product()
        self.assertGreater(product.qty_outgoing, 0)

        action = await product.action_view_outgoing()
        self.assertIn(str(transfer.id), action.get("global_filter") or "")

    async def test_unreservable_delivery_is_counted_and_listed(self):
        """The case the count comments call out: a confirmed outbound transfer with no
        stock to reserve stays pending carrying only a plan, never a line."""
        self._require_fixtures()
        transfer = await self._transfer_with_plan(
            self.delivery_type, self.stock_location, self.output_location, confirm=True
        )

        product = await self._reread_product()
        self.assertGreater(product.qty_outgoing, 0, "unreservable demand is still outgoing")

        action = await product.action_view_outgoing()
        self.assertIn(str(transfer.id), action.get("global_filter") or "")

    async def test_variant_link_matches_its_count(self):
        self._require_fixtures()
        transfer = await self._transfer_with_plan(
            self.delivery_type, self.stock_location, self.output_location, confirm=True
        )

        variant = await self._reread_variant()
        self.assertGreater(variant.qty_outgoing, 0)

        action = await variant.action_view_outgoing()
        self.assertIn(str(transfer.id), action.get("global_filter") or "")
