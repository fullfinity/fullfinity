# SPDX-License-Identifier: Apache-2.0
"""A dropship is a real stock movement, and every record it writes must accept it.

A dropship goes Suppliers -> Customers: the goods never enter our locations, so nothing
about our stock levels changes. What still happens is the *recording* — the move, its
ledger row, and, when the goods are tracked, its lot traceability. Each of those is a
Selection mirroring `TransferType.move_type`, and each has to carry "Dropship" or the
transfer cannot be validated at all.

`TransferMove.move_type` and `StockLedger.transaction_type` were fixed for exactly this;
`LotTraceability.move_type` was missed. That one is written only for a move carrying a LOT,
so a dropship of plain goods worked and a dropship of a serialised product failed at the
last write of `_record_moves` with "Move Type: 'Dropship' is not one of the available
options" — the tracked case is the one nobody had run.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k DropshipMoveRecords
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestDropshipMoveRecords(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.company = await Company.create(name="Dropship Records Co")
        # Both ends are virtual on a dropship — that is what makes it one.
        self.supplier_location = await Location.create(
            name="DS Supplier", location_type="Supplier"
        )
        self.customer_location = await Location.create(
            name="DS Customer", location_type="Customer"
        )

        serialised = await Product.create(
            name="DS Serialised Widget", track_inventory=True, tracking="Serial"
        )
        plain = await Product.create(
            name="DS Plain Widget", track_inventory=True, tracking="None"
        )
        self.serialised_variant = await ProductVariant.filter(product=serialised).first()
        self.plain_variant = await ProductVariant.filter(product=plain).first()

    async def _dropship(self, variant, lot=None):
        TransferMove = get_model("TransferMove")
        return await TransferMove.record(
            product_variant=variant,
            quantity=1,
            source_location=self.supplier_location,
            dest_location=self.customer_location,
            move_type="Dropship",
            lot=lot,
            origin="DS-TEST",
        )

    async def test_a_dropship_of_serialised_goods_records_its_traceability(self):
        Lot = get_model("Lot")
        LotTraceability = get_model("LotTraceability")
        await self.serialised_variant.fetch_related("product")
        lot = await Lot.create(
            name="DS-SERIAL-0001",
            product=self.serialised_variant.product_id,
        )

        move = await self._dropship(self.serialised_variant, lot=lot)

        entries = await LotTraceability.filter(transfer_move=move.id).all()
        self.assertEqual(
            len(entries),
            1,
            "a move on a tracked lot writes exactly one traceability row",
        )
        self.assertEqual(
            entries[0].move_type,
            "Dropship",
            "the row records the shape of the movement it came from, verbatim",
        )

    async def test_the_move_and_its_ledger_row_say_dropship_too(self):
        """The two mirrors that were already fixed — kept honest alongside the third."""
        StockLedger = get_model("StockLedger")

        move = await self._dropship(self.plain_variant)

        self.assertEqual(move.move_type, "Dropship")
        ledger = await StockLedger.filter(transfer_move=move.id).all()
        self.assertTrue(ledger, "a dropship is still a transaction the ledger records")
        self.assertTrue(all(row.transaction_type == "Dropship" for row in ledger))

    async def test_untracked_goods_write_no_traceability_at_all(self):
        """Why the gap went unnoticed: without a lot, the failing row is never written."""
        LotTraceability = get_model("LotTraceability")

        move = await self._dropship(self.plain_variant)

        self.assertEqual(await LotTraceability.filter(transfer_move=move.id).count(), 0)
