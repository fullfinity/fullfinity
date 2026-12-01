# SPDX-License-Identifier: Apache-2.0
"""A standard-costed product is carried at its standard; what making it really cost
beyond that is the production variance, on the ledger.

Settling a production run used to fold the whole difference between what the components
cost and what the output was valued at into the finished goods — meant for a rounding cent,
but for a Standard product it is the entire production variance, so the goods ended at
actual cost and standard costing was a fiction for anything made in-house.

Pinned here, through real manufacturing orders and unbuilds:
- a Standard product's layers stay at standard, over and under;
- the variance is posted to the `production_variance` role (debit when the run cost more);
- the stock valuation account equals the cost layers, and production holds nothing;
- partial production, by-products and unbuilds settle the same way;
- an actual-cost (FIFO) product is unchanged: it carries what went in, no variance.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory_accounting -k test_production_variance
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.Q import Sum
from fullfinity.engine.testing import TestCase


class TestProductionVariance(TestCase):
    requires_modules = ["mrp"]

    async def setUp(self):
        sfx = uuid.uuid4().hex[:6]
        Account = get_model("Account")
        usd = await get_model("Currency").filter(name="USD").first()
        self.currency = usd
        self.company = (await get_model("Company").create(name=f"Variance Co {sfx}", currency=usd.id))[0]
        cid = self.company.id
        self.valuation = await Account.create(name=f"PV Stock {sfx}", code=f"VAL{sfx}", type="Current Assets")
        self.variance_account = await Account.create(name=f"PV Variance {sfx}", code=f"VAR{sfx}", type="Cost of Revenue")
        self.adjustment = await Account.create(name=f"PV Adjust {sfx}", code=f"ADJ{sfx}", type="Expense")
        for acct in (self.valuation, self.variance_account, self.adjustment):
            await acct.update(companies=[["link", cid]])
        # The company's Key Account for the role, as a user maps it.
        await get_model("AccountRoleMapping").set_account("production_variance", self.variance_account, cid)
        seq = await get_model("Sequence").create(name=f"PV Seq {sfx}", prefix=f"PV{sfx}-", next_number=1, size=5)
        journal = await get_model("Journal").create(
            name=f"PV Inventory {sfx}", type="Miscellaneous", company=cid, currency=usd.id,
            numbering_sequence=seq.id,
        )
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("inventory_journal", journal.id, cid)
        await CompanyConfig.set_value("perpetual_inventory", True, cid)

        self.warehouse = await get_model("Warehouse").main_for_company(cid)
        if self.warehouse is None:
            self.warehouse = (await get_model("Warehouse").create(name=f"PV {sfx}", code=f"V{sfx[:4]}", company=cid))[0]
        await self.warehouse.fetch_related("location_stock")
        self.stock = self.warehouse.location_stock
        self.sfx = sfx
        self.categories = {}

    async def _category(self, method):
        if method not in self.categories:
            category = (await get_model("ProductCategory").create(
                name=f"PV {method} {self.sfx}", costing_method=method))[0]
            await category.update(
                stock_valuation_account=self.valuation.id, stock_adjustment_account=self.adjustment.id,
            )
            self.categories[method] = category
        return self.categories[method]

    async def _variant(self, code, method, cost):
        category = await self._category(method)
        with as_company(self.company.id):
            product = (await get_model("Product").create(
                name=f"PV {code} {self.sfx}", default_code=f"PV{code}-{self.sfx}", track_inventory=True,
                tracking="None", category=category.id, cost_price=cost, company=self.company.id,
            ))[0]
            return await get_model("ProductVariant").filter(product=product.id).first()

    async def _kit(self, kit_method, kit_cost, component_method="FIFO", byproduct=None):
        """A kit of 1 frame + 2 tops. Frames are bought at 100 and tops at 40, against
        master costs of 90 and 45 — so one kit actually costs 180."""
        self.frame = await self._variant("FRAME", component_method, 90.0)
        self.top = await self._variant("TOP", component_method, 45.0)
        self.kit = await self._variant("KIT", kit_method, kit_cost)
        with as_company(self.company.id):
            self.bom = (await get_model("Bom").create(product=self.kit.product_id, quantity=1.0))[0]
            BomLine = get_model("BomLine")
            await BomLine.create(bom=self.bom.id, component_variant=self.frame.id, quantity=1.0)
            await BomLine.create(bom=self.bom.id, component_variant=self.top.id, quantity=2.0)
            if byproduct is not None:
                variant, qty, share = byproduct
                await BomLine.create(bom=self.bom.id, component_variant=variant.id, quantity=qty,
                                     is_byproduct=True, cost_share=share)
            Move = get_model("TransferMove")
            await Move.record(product_variant=self.frame, quantity=10, dest_location=self.stock,
                              move_type="Adjustment", unit_cost=100.0, origin="test")
            await Move.record(product_variant=self.top, quantity=20, dest_location=self.stock,
                              move_type="Adjustment", unit_cost=40.0, origin="test")

    async def _produce(self, order_qty, produce_qty=None):
        MO = get_model("ManufacturingOrder")
        with as_company(self.company.id):
            mo = (await MO.create(product_variant=self.kit.id, bom=self.bom.id, quantity=order_qty,
                                  warehouse=self.warehouse.id, currency=self.currency.id,
                                  company=self.company.id))[0]
            await mo.action_confirm()
            mo = await MO.filter(id=mo.id).get()
            wizard = await get_model("ProduceWizard").new(
                {"manufacturing_order": mo.id, "quantity": produce_qty or order_qty})
            await wizard.action_produce()
            return await MO.filter(id=mo.id).get()

    async def _gl(self, account):
        lines = await get_model("JournalEntryLine").filter(account=account.id).prefetch_related("entry").all()
        return round(sum(l.debit - l.credit for l in lines if l.entry and l.entry.state == "Posted"), 2)

    async def _layers(self, variant=None, location=None):
        """(Σ value, Σ open quantity, Σ open value) of the company's layers."""
        filters = {"company": self.company.id}
        if variant is not None:
            filters["product_variant"] = variant.id
        if location is not None:
            filters["location"] = location.id
        with as_company(self.company.id):
            rows = await get_model("CostLayer").filter(**filters).values_list(
                "total_cost", "remaining_qty", "remaining_value").all()
        return (round(sum(float(r[0] or 0) for r in rows), 2),
                round(sum(float(r[1] or 0) for r in rows), 3),
                round(sum(float(r[2] or 0) for r in rows), 2))

    async def _assert_books_agree(self):
        """The stock valuation account is the cost layers, and production holds nothing."""
        total, _qty, _open = await self._layers()
        self.assertAlmostEqual(await self._gl(self.valuation), total, places=2,
                               msg="stock valuation account vs cost layers")
        with as_company(self.company.id):
            rows = await (
                get_model("CostLayer").filter(company=self.company.id, location__location_type="Production")
                .order_by().annotate(book=Sum("total_cost"), held=Sum("remaining_value"),
                                     qty=Sum("quantity"), open_qty=Sum("remaining_qty"))
                .group_by("product_variant__id").all()
            )
        for row in rows:
            for key in ("book", "held", "qty", "open_qty"):
                self.assertAlmostEqual(float(row[key] or 0), 0.0, places=2, msg=f"left at production: {row}")

    # ------------------------------------------------------------------ standard
    async def test_standard_output_over_standard_books_an_adverse_variance(self):
        await self._kit("Standard", 150.0)
        await self._produce(3)
        value, qty, held = await self._layers(self.kit, self.stock)
        self.assertEqual(qty, 3.0)
        self.assertAlmostEqual(value, 450.0, places=2, msg="kits must be carried at standard")
        self.assertAlmostEqual(held, 450.0, places=2)
        # 3 × (180 actual − 150 standard)
        self.assertAlmostEqual(await self._gl(self.variance_account), 90.0, places=2)
        await self._assert_books_agree()

    async def test_standard_output_under_standard_books_a_favourable_variance(self):
        await self._kit("Standard", 200.0)
        await self._produce(2)
        value, qty, held = await self._layers(self.kit, self.stock)
        self.assertEqual(qty, 2.0)
        self.assertAlmostEqual(value, 400.0, places=2)
        self.assertAlmostEqual(held, 400.0, places=2)
        self.assertAlmostEqual(await self._gl(self.variance_account), -40.0, places=2)
        await self._assert_books_agree()

    async def test_partial_production_settles_each_run(self):
        await self._kit("Standard", 150.0)
        mo = await self._produce(3, produce_qty=2)
        self.assertAlmostEqual(await self._gl(self.variance_account), 60.0, places=2)
        await self._assert_books_agree()
        MO = get_model("ManufacturingOrder")
        with as_company(self.company.id):
            backorder = await MO.filter(backorder_of=mo.id).first()
            self.assertIsNotNone(backorder, "partial production must leave a backorder")
            wizard = await get_model("ProduceWizard").new(
                {"manufacturing_order": backorder.id, "quantity": backorder.quantity})
            await wizard.action_produce()
        value, qty, _held = await self._layers(self.kit, self.stock)
        self.assertEqual(qty, 3.0)
        self.assertAlmostEqual(value, 450.0, places=2)
        self.assertAlmostEqual(await self._gl(self.variance_account), 90.0, places=2)
        await self._assert_books_agree()

    async def test_standard_main_with_a_costed_byproduct(self):
        """The by-product takes its share of the expected build cost; the main product
        stays at standard; the rest is variance."""
        scrap_metal = await self._variant("SCRAP", "FIFO", 0.0)
        await self._kit("Standard", 150.0, byproduct=(scrap_metal, 1.0, 10.0))
        await self._produce(2)
        kit_value, _q, _h = await self._layers(self.kit, self.stock)
        self.assertAlmostEqual(kit_value, 300.0, places=2)
        # The bill's build cost at the components' current cost: 100 + 2 × 40 = 180 a
        # kit, of which the by-product carries 10 %.
        scrap_value, scrap_qty, _h = await self._layers(scrap_metal, self.stock)
        self.assertEqual(scrap_qty, 2.0)
        self.assertAlmostEqual(scrap_value, 36.0, places=2)
        # Consumed 360 = 300 kits + 36 by-product + 24 variance.
        self.assertAlmostEqual(await self._gl(self.variance_account), 24.0, places=2)
        await self._assert_books_agree()

    async def test_unbuilding_a_standard_product(self):
        """Taking a standard kit apart returns its standard to the components it is made
        of — shared by what each would cost — and leaves production empty."""
        await self._kit("Standard", 150.0)
        await self._produce(1)
        variance_after_build = await self._gl(self.variance_account)
        with as_company(self.company.id):
            unbuild = (await get_model("UnbuildOrder").create(
                product=self.kit.product_id, product_variant=self.kit.id, bom=self.bom.id, quantity=1,
                source_location=self.stock.id, dest_location=self.stock.id,
            ))[0]
            await unbuild.action_unbuild()
        kit_value, kit_qty, _h = await self._layers(self.kit, self.stock)
        self.assertEqual(kit_qty, 0.0)
        self.assertAlmostEqual(kit_value, 0.0, places=2)
        # 150 shared by what each component costs now: a frame 100, two tops 2 × 40.
        _v, _q, frame_held = await self._layers(self.frame)
        self.assertAlmostEqual(frame_held, 9 * 100.0 + 83.33, places=2)
        _v, _q, top_held = await self._layers(self.top)
        self.assertAlmostEqual(top_held, 18 * 40.0 + 66.67, places=2)
        self.assertAlmostEqual(await self._gl(self.variance_account), variance_after_build, places=2,
                               msg="an unbuild whose components can carry the value has no variance")
        await self._assert_books_agree()

    async def test_unbuild_into_standard_components_books_the_variance(self):
        await self._kit("FIFO", 0.0, component_method="Standard")
        await self._produce(1)
        # Standard components went in at 90 + 2 × 45 = 180; the kit carries that.
        kit_value, _q, _h = await self._layers(self.kit, self.stock)
        self.assertAlmostEqual(kit_value, 180.0, places=2)
        with as_company(self.company.id):
            # Raise the frame's standard: taking the kit apart returns more than it carried.
            await get_model("Product").filter(id=self.frame.product_id).update(cost_price=100.0)
            unbuild = (await get_model("UnbuildOrder").create(
                product=self.kit.product_id, product_variant=self.kit.id, bom=self.bom.id, quantity=1,
                source_location=self.stock.id, dest_location=self.stock.id,
            ))[0]
            await unbuild.action_unbuild()
        self.assertAlmostEqual(await self._gl(self.variance_account), -10.0, places=2)
        await self._assert_books_agree()

    async def test_standard_product_with_no_standard_set_is_not_written_off(self):
        """A Standard product nobody has given a cost has no standard to hold it at: what is
        made is carried at what it cost, not written off in full as a variance."""
        await self._kit("Standard", 0.0)
        await self._produce(2)
        value, qty, _held = await self._layers(self.kit, self.stock)
        self.assertEqual(qty, 2.0)
        self.assertAlmostEqual(value, 360.0, places=2)
        self.assertAlmostEqual(await self._gl(self.variance_account), 0.0, places=2)
        await self._assert_books_agree()

    # ------------------------------------------------------------------ actual cost
    async def test_fifo_output_is_unchanged(self):
        await self._kit("FIFO", 0.0)
        await self._produce(3)
        value, qty, held = await self._layers(self.kit, self.stock)
        self.assertEqual(qty, 3.0)
        self.assertAlmostEqual(value, 540.0, places=2, msg="FIFO kits carry what went in")
        self.assertAlmostEqual(held, 540.0, places=2)
        self.assertAlmostEqual(await self._gl(self.variance_account), 0.0, places=2)
        with as_company(self.company.id):
            posted = await get_model("JournalEntryLine").filter(account=self.variance_account.id).exists()
        self.assertFalse(posted, "an actual-cost run has no variance to post")
        await self._assert_books_agree()
