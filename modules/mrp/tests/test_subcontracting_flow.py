# SPDX-License-Identifier: Apache-2.0
"""Work given to an outside assembler travels one hop further than work done here.

Naming a vendor on a bill used to do exactly one thing: suppress the work orders. The
components were still picked into our own Production location, so an order sent out for
assembly consumed its parts here, in a building they had never been shipped to — and the
question "what of ours is sitting at that vendor" had no answer at all, because nothing
modelled their site.
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class SubcontractFlowBase(MRPTestBase):
    async def setUp(self):
        await super().setUp()
        Contact = get_model("Contact")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.assembler = await Contact.create(name="Outside Assembler", is_vendor=True)
        self.sc_product = await Product.create(
            name="Assembled Outside", track_inventory=True, company=self.company
        )
        self.sc_variant = await ProductVariant.filter(
            product=self.sc_product, active=True
        ).first()
        self.sc_bom = await Bom.create(
            product=self.sc_product, quantity=1.0, subcontractor=self.assembler
        )
        await BomLine.create(
            bom=self.sc_bom, component_variant=self.comp_a_variant, quantity=2.0, sequence=10
        )

    async def _confirmed_subcontract_mo(self, quantity=4.0):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await ManufacturingOrder.create(
            product_variant=self.sc_variant,
            bom=self.sc_bom,
            quantity=quantity,
            warehouse=self.warehouse,
            currency=self.currency,
        )
        await mo.action_confirm()
        return await ManufacturingOrder.filter(id=mo.id).first()


class TestTheVendorHasAPlace(SubcontractFlowBase):

    async def test_a_subcontractors_site_is_resolved_on_first_use(self):
        """Nobody is told to pre-create a location for a vendor, so the first order for
        each one would otherwise fail on setup that was never asked for."""
        Location = get_model("Location")
        site = await Location.resolve_subcontracting(self.assembler, self.warehouse)
        self.assertIsNotNone(site)
        self.assertEqual(site.subcontractor_id, self.assembler.id)

    async def test_resolving_twice_returns_the_same_place(self):
        Location = get_model("Location")
        first = await Location.resolve_subcontracting(self.assembler, self.warehouse)
        second = await Location.resolve_subcontracting(self.assembler, self.warehouse)
        self.assertEqual(first.id, second.id)

    async def test_the_site_holds_stock_rather_than_consuming_it(self):
        """A Supplier-type location would expense the components the day they shipped and
        conjure them back on receipt. They are still ours while they sit on that bench."""
        Location = get_model("Location")
        site = await Location.resolve_subcontracting(self.assembler, self.warehouse)
        self.assertEqual(site.location_type, "Storage")


class TestComponentsTravelToTheVendor(SubcontractFlowBase):

    async def _chain(self, mo):
        Transfer = get_model("Transfer")
        transfers = []
        current = mo.picking_transfer
        seen = set()
        while current and current.id not in seen:
            seen.add(current.id)
            fresh = await Transfer.filter(id=current.id).first()
            await fresh.fetch_related("source_location", "dest_location")
            transfers.append(fresh)
            nxt = await Transfer.filter(origin_transfer=fresh.id).first()
            current = nxt
        return transfers

    async def test_the_chain_gains_a_leg_that_ships_to_the_vendor(self):
        Location = get_model("Location")
        mo = await self._confirmed_subcontract_mo()
        site = await Location.resolve_subcontracting(self.assembler, self.warehouse)

        await mo.fetch_related("picking_transfer")
        chain = await self._chain(mo)

        self.assertGreaterEqual(len(chain), 2, "a subcontracted order needs a resupply leg")
        resupply = chain[-2]
        self.assertEqual(
            resupply.dest_location_id,
            site.id,
            "components must be shipped to the assembler's site, not into our own floor",
        )

    async def test_consumption_happens_at_the_vendors_site(self):
        Location = get_model("Location")
        mo = await self._confirmed_subcontract_mo()
        site = await Location.resolve_subcontracting(self.assembler, self.warehouse)

        await mo.fetch_related("component_transfer")
        consuming = mo.component_transfer
        await consuming.fetch_related("source_location")
        self.assertEqual(
            consuming.source_location_id,
            site.id,
            "the consuming leg must take parts off the assembler's bench",
        )

    async def test_nothing_is_consumed_before_it_has_been_sent(self):
        """The consuming leg waits behind the leg that ships to them — the constraint
        stated, rather than a warehouse being trusted to do them in order."""
        mo = await self._confirmed_subcontract_mo()
        await mo.fetch_related("component_transfer")
        self.assertEqual(mo.component_transfer.chain_state, "Pending")

    async def test_work_done_here_still_goes_straight_to_production(self):
        """The extra hop belongs to subcontracting alone — an in-house order is untouched."""
        mo = await self._create_and_confirm_mo(quantity=2.0)
        await mo.fetch_related("component_transfer", "production_location")
        consuming = mo.component_transfer
        await consuming.fetch_related("dest_location")
        self.assertEqual(consuming.dest_location.location_type, "Production")


class TestWhoDeliversTheGoods(SubcontractFlowBase):

    async def test_an_order_with_no_purchase_behind_it_delivers_its_own_output(self):
        """Subcontracting without a purchase order is a real flow — we send parts, they
        build, and producing the order is what brings the goods back in."""
        mo = await self._confirmed_subcontract_mo()
        self.assertTrue(await mo.delivers_own_finished_goods())
