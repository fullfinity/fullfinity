# SPDX-License-Identifier: Apache-2.0
"""What a bill of materials means follows from its product, and what remains enforceable.

A bill carries no kind. On a product declared a kit it lists what the bundle explodes into;
on anything else it lists what is consumed to build the thing. So "kit" and "produced as a
stocked unit" are not two states to keep apart with a rule — they are one declaration, and
the contradiction is unwritable.

That deleted most of what this file used to assert. Three things still need enforcing, and
they are what it covers now:

  * a bill needs somewhere to land — neither a kit nor stocked means it has nothing to do;
  * a bill never moves the declaration on its own (archiving one re-natures nothing), while
    the declaration IS free to move under a live bill and re-purpose it — that reinterpretation
    is what a kind-less bill exists for, not a hazard to refuse;
  * a kit's bill cannot drive a manufacturing order or an unbuild.

Plus the replacement for the old `type='Subcontract'`: naming a vendor is what marks a bill
subcontracted, which means one product can carry an in-house bill and a vendor bill at once —
something a single type value could never express without a second bill told apart only by
`sequence`.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k bill_ or -k kit_
"""

from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.testing import TestCase


class TestWhatABillMeansFollowsItsProduct(TestCase):
    async def _kit(self, name):
        return await get_model("Product").create(name=name, is_kit=True)

    async def _stocked(self, name):
        return await get_model("Product").create(name=name, track_inventory=True)

    async def _bom(self, product, **vals):
        return await get_model("Bom").create(product=product, quantity=1.0, **vals)

    async def _reread(self, product):
        return await get_model("Product").filter(id=product.id).bypass_cache().first()

    # --- a bill needs somewhere to land -------------------------------------------

    async def test_bill_on_a_kit_is_an_explosion_list(self):
        kit = await self._kit("Bill Kit")
        bom = await self._bom(kit)
        await bom.fetch_related("product")
        self.assertTrue(bom.product.is_kit)

    async def test_bill_on_a_stocked_product_is_a_production_bill(self):
        stocked = await self._stocked("Bill Stocked")
        bom = await self._bom(stocked)
        await bom.fetch_related("product")
        self.assertFalse(bom.product.is_kit)

    async def test_bill_on_neither_is_refused(self):
        """Nothing to explode into, and nowhere to receive what it builds."""
        neither = await get_model("Product").create(name="Bill Service", track_inventory=False)
        with self.assertRaises(ValidationError):
            await self._bom(neither)

    # --- flipping the declaration re-purposes the bill, it does not break it -------

    async def test_declaring_a_kit_re_purposes_its_bill(self):
        """The same component list, now read as what the bundle explodes into.

        Flipping used to be refused outright while a bill was live, on the grounds that its
        meaning would change. Changing it is the point: the bill deliberately carries no kind
        of its own, so the product's declaration is the only thing that answers the question.
        """
        product = await self._stocked("Flip To Kit")
        bom = await self._bom(product)

        await product.update(is_kit=True)

        fresh = await self._reread(product)
        self.assertTrue(fresh.is_kit)
        self.assertFalse(fresh.track_inventory, "declaring a kit clears the stock settings")

        surviving = await get_model("Bom").filter(id=bom.id).bypass_cache().first()
        self.assertIsNotNone(surviving, "the bill is re-read, not destroyed")
        self.assertTrue(surviving.active)

    async def test_un_declaring_a_kit_re_purposes_its_bill(self):
        """The mirror: the same list becomes what is consumed to build the product."""
        kit = await self._kit("Flip From Kit")
        bom = await self._bom(kit)

        await kit.update(is_kit=False, track_inventory=True)

        fresh = await self._reread(kit)
        self.assertFalse(fresh.is_kit)

        surviving = await get_model("Bom").filter(id=bom.id).bypass_cache().first()
        self.assertIsNotNone(surviving)
        self.assertTrue(surviving.active)

    async def test_archiving_the_bill_does_not_re_nature_the_product(self):
        """The drift direction that IS refused: a bill never moves the declaration itself."""
        product = await self._stocked("Archive Then Flip")
        bom = await self._bom(product)
        await bom.update(active=False)

        still = await self._reread(product)
        self.assertFalse(still.is_kit, "archiving a bill says nothing about what the product is")

        await product.update(is_kit=True)
        fresh = await self._reread(product)
        self.assertTrue(fresh.is_kit)
        self.assertFalse(fresh.track_inventory, "declaring a kit clears the stock settings")

    # --- a kit's bill cannot be produced ------------------------------------------

    async def test_manufacturing_order_refuses_a_kits_bill(self):
        kit = await self._kit("MO Refuses Kit")
        bom = await self._bom(kit)
        variant = await get_model("ProductVariant").filter(product=kit).first()
        with self.assertRaises(UserError):
            await get_model("ManufacturingOrder").create(
                product_variant=variant, bom=bom, quantity=1.0
            )

    async def test_unbuild_refuses_a_kits_bill(self):
        """A kit was never assembled, so there is nothing to take apart."""
        kit = await self._kit("Unbuild Refuses Kit")
        bom = await self._bom(kit)
        variant = await get_model("ProductVariant").filter(product=kit).first()
        with self.assertRaises(UserError):
            await get_model("UnbuildOrder").create(
                product=kit, product_variant=variant, bom=bom, quantity=1.0
            )

    # --- subcontracting is the vendor, not a type ---------------------------------

    async def test_in_house_and_vendor_bills_coexist_on_one_product(self):
        """The thing a single `type` value could never say: built here AND by a vendor.

        Two vendors, or a vendor plus in-house, used to need two "Subcontract" bills that
        `find_bom` could only tell apart by `sequence`. Now the vendor field distinguishes
        them, so the order picks the bill matching how it is actually being built.
        """
        vendor = await get_model("Contact").create(name="Coexist Vendor", is_vendor=True)
        product = await self._stocked("Built Both Ways")

        in_house = await self._bom(product)
        farmed_out = await self._bom(product, subcontractor=vendor)

        self.assertIsNone(in_house.subcontractor_id)
        self.assertEqual(farmed_out.subcontractor_id, vendor.id)
