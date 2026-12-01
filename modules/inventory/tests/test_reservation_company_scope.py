# SPDX-License-Identifier: Apache-2.0
"""Stock reservation must not reach into another company's stock.

`reserve_stock` resolves the company from the location's warehouse and then searches the
location subtree by PATH — `complete_name__startswith="WH/Stock"`. Location paths are not
unique across companies: every company running a warehouse has a "WH/Stock". The company was
being resolved and then never used in either the Location or the StockLevel query, so a
second company's identically-named storage locations joined the candidate set and their
stock could be reserved against this company's transfer.

Nothing else constrains these reads: reservation runs from a transfer button and from
sale-order confirmation, both of which may execute with no user (a background confirmation,
a scheduled run), and the ambient company filter is inert when there is no user.
"""

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase


class ReservationCompanyScopeTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        StockLevel = get_model("StockLevel")

        cls.co_a = await Company.create(name="Reserve Scope A")
        cls.co_b = await Company.create(name="Reserve Scope B")

        # Both companies run a warehouse whose stock location shares the SAME path.
        cls.wh_a = await Warehouse.create(name="Reserve WH A", code="RSA", company=cls.co_a)
        cls.wh_b = await Warehouse.create(name="Reserve WH B", code="RSB", company=cls.co_b)
        await cls.wh_a.fetch_related("location_stock")
        await cls.wh_b.fetch_related("location_stock")
        cls.loc_a = cls.wh_a.location_stock
        cls.loc_b = cls.wh_b.location_stock

        cls.product = await Product.create(
            name="Reserve Scope Product", track_inventory=True
        )
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

        # Company A has NO stock. Company B has plenty.
        await StockLevel.create(
            product_variant=cls.variant, location=cls.loc_b, quantity=100
        )

    async def test_reservation_does_not_consume_another_companys_stock(self):
        Reservation = get_model("StockReservation")
        env = env_ctx.get()

        # Give both stock locations the same path, so a path match would cross companies.
        shared_path = self.loc_a.complete_name or self.loc_a.name
        await self.loc_b.update(complete_name=shared_path)

        original = env.active_company_ids
        try:
            # No selection — the situation during a background confirmation, where the
            # ambient filter does nothing and only the explicit predicate protects us.
            env.active_company_ids = []
            reservations = await Reservation.reserve_stock(
                product_variant=self.variant,
                location=self.loc_a,
                quantity=10,
                allow_partial=True,
            )
        finally:
            env.active_company_ids = original

        reserved = sum(r.quantity for r in (reservations or []))
        assert reserved == 0, (
            f"company A has no stock, but {reserved} units were reserved — the location "
            f"path match reached into company B's identically-named stock location"
        )
