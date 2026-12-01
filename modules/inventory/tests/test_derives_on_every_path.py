# SPDX-License-Identifier: Apache-2.0
"""What inventory records derive holds however they were created — not only on the form.

A form effect runs only when a person changes a field on a screen. A record created through
the REST API, an import, an assistant or another module's code never runs one, so every value
only an effect filled came out missing: a transfer with no warehouse (refused), a replenishment
rule watching a branch's shelf but filed under the main warehouse, a bill of materials naming a
variant of no product, a lot of a serial-tracked product typed "Lot", a row counted in packs
whose quantity stayed 0. Each of those is an editable stored compute now; these drive the API
path (create with the trigger only), the caller's own value standing, a later write of the
trigger deriving again, and the form path.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k test_derives_on_every_path
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class _InventoryFixture(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tag = uuid.uuid4().hex[:6].upper()
        company = await get_user_company(None)
        Warehouse = get_model("Warehouse")
        Location = get_model("Location")
        cls.warehouse = (await Warehouse.create(
            name=f"Derive WH {cls.tag}", code=f"D{cls.tag[:4]}", company=company.id,
        ))[0]
        cls.branch = (await Warehouse.create(
            name=f"Derive Branch {cls.tag}", code=f"B{cls.tag[:4]}", company=company.id,
        ))[0]
        await cls.warehouse.fetch_related("location_stock")
        await cls.branch.fetch_related("location_stock")
        cls.supplier = (await Location.create(
            name=f"Derive Vendors {cls.tag}", location_type="Supplier",
        ))[0]
        TransferType = get_model("TransferType")
        cls.receipt_type = (await TransferType.create(
            name=f"Derive Receipts {cls.tag}", code=f"DIN{cls.tag[:3]}", direction="Inbound",
            move_type="Receipt", warehouse=cls.warehouse.id,
            default_source_location=cls.supplier.id,
            default_dest_location=cls.warehouse.location_stock.id,
        ))[0]
        cls.branch_type = (await TransferType.create(
            name=f"Derive Branch Receipts {cls.tag}", code=f"BIN{cls.tag[:3]}",
            direction="Inbound", move_type="Receipt", warehouse=cls.branch.id,
            default_source_location=cls.supplier.id,
            default_dest_location=cls.branch.location_stock.id,
        ))[0]

        Product = get_model("Product")
        cls.product = (await Product.create(
            name=f"Derive Part {cls.tag}", track_inventory=True, tracking="None",
        ))[0]
        await cls.product.fetch_related("uom")
        cls.unit = cls.product.uom
        cls.dozen = await get_model("UoM").filter(category=cls.unit.category_id, factor=12.0).first()
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()
        cls.box = (await get_model("ProductPackaging").create(
            name=f"Box of 12 {cls.tag}", product=cls.product.id, qty=12.0,
        ))[0]
        other = (await Product.create(
            name=f"Derive Other {cls.tag}", track_inventory=True, tracking="None",
        ))[0]
        cls.other_variant = await get_model("ProductVariant").filter(product=other.id).first()

    async def _transfer(self, **vals):
        vals.setdefault("transfer_type", self.receipt_type.id)
        return (await get_model("Transfer").create(**vals))[0]


class TransferDerivesFromTypeTest(_InventoryFixture):

    async def test_an_api_transfer_takes_its_type_s_warehouse_and_locations(self):
        transfer = await self._transfer()
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.warehouse_id, self.warehouse.id, "it used to be refused")
        self.assertEqual(transfer.source_location_id, self.supplier.id)
        self.assertEqual(transfer.dest_location_id, self.warehouse.location_stock.id)

    async def test_a_blank_location_handed_in_is_derived(self):
        transfer = await self._transfer(source_location=None, dest_location=None)
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.source_location_id, self.supplier.id)
        self.assertEqual(transfer.dest_location_id, self.warehouse.location_stock.id)

    async def test_what_the_caller_gives_stands_until_the_type_changes(self):
        Transfer = get_model("Transfer")
        transfer = await self._transfer(dest_location=self.branch.location_stock.id)
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.dest_location_id, self.branch.location_stock.id)

        await transfer.update(scheduled_date=transfer.scheduled_date)
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.dest_location_id, self.branch.location_stock.id)

        await transfer.update(transfer_type=self.branch_type.id)
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.warehouse_id, self.branch.id)
        self.assertEqual(transfer.dest_location_id, self.branch.location_stock.id)

    async def test_the_form_derives_the_same_header(self):
        Transfer = get_model("Transfer")
        transfer = await self._transfer()
        on_form = await Transfer.new({"id": transfer.id, "transfer_type": self.branch_type.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("transfer_type")
        self.assertEqual(on_form.warehouse.id, self.branch.id)
        self.assertEqual(on_form.dest_location.id, self.branch.location_stock.id)
        for field in ("warehouse", "dest_location"):
            self.assertIn(field, changed, f"{field} derived but never reported to the browser")


class PlanAndLineDeriveTest(_InventoryFixture):

    async def test_a_plan_takes_the_product_unit_and_counts_its_packs(self):
        Plan = get_model("TransferPlan")
        transfer = await self._transfer()
        plan = (await Plan.create(
            transfer=transfer.id, product_variant=self.variant.id,
            packaging=self.box.id, packaging_qty=3.0,
        ))[0]
        plan = await Plan.filter(id=plan.id).first()
        self.assertEqual(plan.uom_id, self.unit.id)
        self.assertEqual(plan.quantity, 36.0, "0 here is the row the API used to store")

        # Recounting the packs counts the quantity again; a quantity written on its own
        # stands.
        await plan.update(packaging_qty=2.0)
        plan = await Plan.filter(id=plan.id).first()
        self.assertEqual(plan.quantity, 24.0)
        await plan.update(quantity=30.0)
        plan = await Plan.filter(id=plan.id).first()
        self.assertEqual(plan.quantity, 30.0)

    async def test_a_plan_without_packs_keeps_its_quantity_and_given_unit(self):
        if self.dozen is None:
            self.skipTest("no 12x unit in the product's unit category")
        Plan = get_model("TransferPlan")
        transfer = await self._transfer()
        plan = (await Plan.create(
            transfer=transfer.id, product_variant=self.variant.id, quantity=7.0,
            uom=self.dozen.id,
        ))[0]
        plan = await Plan.filter(id=plan.id).first()
        self.assertEqual(plan.quantity, 7.0)
        self.assertEqual(plan.uom_id, self.dozen.id)

        await plan.update(product_variant=self.other_variant.id)
        plan = await Plan.filter(id=plan.id).first()
        await self.other_variant.fetch_related("product")
        self.assertEqual(plan.uom_id, self.other_variant.product.uom_id)

    async def test_picking_a_pack_on_the_form_means_one_of_them(self):
        Plan = get_model("TransferPlan")
        transfer = await self._transfer()
        plan = (await Plan.create(
            transfer=transfer.id, product_variant=self.variant.id, quantity=5.0,
        ))[0]
        on_form = await Plan.new({"id": plan.id, "packaging": self.box.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("packaging")
        self.assertEqual(on_form.packaging_qty, 1.0)
        self.assertEqual(on_form.quantity, 12.0)
        self.assertIn("quantity", changed)

    async def test_an_operation_line_counts_its_packs_and_takes_the_unit(self):
        Line = get_model("TransferLine")
        transfer = await self._transfer()
        line = (await Line.create(
            transfer=transfer.id, product_variant=self.variant.id,
            packaging=self.box.id, packaging_qty=2.0,
        ))[0]
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.uom_id, self.unit.id)
        self.assertEqual(line.planned_qty, 24.0)

        given = (await Line.create(
            transfer=transfer.id, product_variant=self.variant.id,
            packaging=self.box.id, packaging_qty=2.0, planned_qty=20.0,
        ))[0]
        given = await Line.filter(id=given.id).first()
        self.assertEqual(given.planned_qty, 20.0, "a quantity the caller gives stands")

        on_form = await Line.new({"id": line.id, "packaging_qty": 4.0}, False)
        on_form, changed = await on_form.trigger_ui_effects("packaging_qty")
        self.assertEqual(on_form.planned_qty, 48.0)
        self.assertIn("planned_qty", changed)

    async def test_a_page_of_plans_costs_about_what_one_does(self):
        variants = []
        for index in range(6):
            product = (await get_model("Product").create(
                name=f"Derive Page {self.tag} {index}", track_inventory=True,
            ))[0]
            variants.append(await get_model("ProductVariant").filter(product=product.id).first())

        async def raise_transfer(count):
            commands = [
                ["create", {"product_variant": variants[i % len(variants)].id, "quantity": 1 + i}]
                for i in range(count)
            ]
            Transfer = get_model("Transfer")
            async with self.count_queries() as statements:
                await Transfer.create(transfer_type=self.receipt_type.id, plans=commands)
                await Transfer.flush()
            return statements

        one = await raise_transfer(1)
        thirty = await raise_transfer(30)
        # A ceiling with headroom (see TestCase.count_queries): a unit or pack lookup per row
        # coming back blows straight through it.
        self.assertLessEqual(len(thirty) - len(one), 90, "\n".join(thirty))


class ProductUnitDerivesTest(_InventoryFixture):

    async def _kit(self):
        return (await get_model("Product").create(
            name=f"Derive Kit {uuid.uuid4().hex[:6]}", is_kit=True,
        ))[0]

    async def test_a_bill_named_by_its_variant_takes_the_product_and_unit(self):
        Bom = get_model("Bom")
        kit = await self._kit()
        kit_variant = await get_model("ProductVariant").filter(product=kit.id).first()
        bom = (await Bom.create(product_variant=kit_variant.id, quantity=1.0))[0]
        bom = await Bom.filter(id=bom.id).first()
        self.assertEqual(bom.product_id, kit.id)
        self.assertEqual(bom.uom_id, kit.uom_id)

    async def test_a_bill_keeps_a_given_unit_until_its_product_changes(self):
        if self.dozen is None:
            self.skipTest("no 12x unit in the product's unit category")
        Bom = get_model("Bom")
        kit = await self._kit()
        bom = (await Bom.create(product=kit.id, quantity=1.0, uom=self.dozen.id))[0]
        bom = await Bom.filter(id=bom.id).first()
        self.assertEqual(bom.uom_id, self.dozen.id)
        await bom.update(quantity=2.0)
        bom = await Bom.filter(id=bom.id).first()
        self.assertEqual(bom.uom_id, self.dozen.id)

        other_kit = await self._kit()
        await bom.update(product=other_kit.id)
        bom = await Bom.filter(id=bom.id).first()
        self.assertEqual(bom.uom_id, other_kit.uom_id)

    async def test_picking_a_variant_on_the_form_fills_the_product_and_unit(self):
        Bom = get_model("Bom")
        kit = await self._kit()
        kit_variant = await get_model("ProductVariant").filter(product=kit.id).first()
        on_form = await Bom.new({"product_variant": kit_variant.id, "quantity": 1.0}, False)
        on_form, changed = await on_form.trigger_ui_effects("product_variant")
        self.assertEqual(on_form.product.id, kit.id)
        self.assertEqual(on_form.uom.id, kit.uom_id)
        self.assertEqual(on_form.product_variant.id, kit_variant.id,
                         "filling the product in must not clear the variant that named it")

    async def test_a_component_line_takes_its_unit_and_follows_a_new_component(self):
        BomLine = get_model("BomLine")
        kit = await self._kit()
        bom = (await get_model("Bom").create(product=kit.id, quantity=1.0))[0]
        line = (await BomLine.create(bom=bom.id, component_variant=self.variant.id, quantity=2.0))[0]
        line = await BomLine.filter(id=line.id).first()
        self.assertEqual(line.uom_id, self.unit.id)

        await line.update(component_variant=self.other_variant.id)
        line = await BomLine.filter(id=line.id).first()
        await self.other_variant.fetch_related("product")
        self.assertEqual(line.uom_id, self.other_variant.product.uom_id)

        on_form = await BomLine.new({"id": line.id, "component_variant": self.variant.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("component_variant")
        self.assertEqual(on_form.uom.id, self.unit.id)

    async def test_a_scrap_follows_a_new_product_s_unit(self):
        Scrap = get_model("ScrapOrder")
        scrap = (await Scrap.create(
            product_variant=self.other_variant.id, quantity=1.0,
            source_location=self.warehouse.location_stock.id,
        ))[0]
        await scrap.update(product_variant=self.variant.id)
        scrap = await Scrap.filter(id=scrap.id).first()
        self.assertEqual(scrap.uom_id, self.unit.id)

        on_form = await Scrap.new({"id": scrap.id, "product_variant": self.other_variant.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("product_variant")
        await self.other_variant.fetch_related("product")
        self.assertEqual(on_form.uom.id, self.other_variant.product.uom_id)


class ReplenishmentRuleWarehouseTest(_InventoryFixture):

    async def test_a_rule_files_under_the_warehouse_its_location_is_in(self):
        Rule = get_model("ReplenishmentRule")
        rule = (await Rule.create(
            product_variant=self.variant.id, location=self.branch.location_stock.id,
            minimum_qty=1, maximum_qty=5,
        ))[0]
        rule = await Rule.filter(id=rule.id).first()
        self.assertEqual(
            rule.warehouse_id, self.branch.id,
            "a branch shelf's rule used to be filed under the main warehouse",
        )

        await rule.update(location=self.warehouse.location_stock.id)
        rule = await Rule.filter(id=rule.id).first()
        self.assertEqual(rule.warehouse_id, self.warehouse.id)

        on_form = await Rule.new({"id": rule.id, "location": self.branch.location_stock.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("location")
        self.assertEqual(on_form.warehouse.id, self.branch.id)
        self.assertIn("warehouse", changed)


class LotDerivesFromProductTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tag = uuid.uuid4().hex[:6]
        cls.serial_product = (await get_model("Product").create(
            name=f"Derive Serial {cls.tag}", track_inventory=True, tracking="Serial",
        ))[0]
        cls.perishable = (await get_model("Product").create(
            name=f"Derive Perishable {cls.tag}", track_inventory=True, tracking="Lot",
            use_expiration_dates=True, shelf_life_days=30, removal_lead_days=5,
            alert_lead_days=10,
        ))[0]

    async def test_a_serial_product_s_lot_is_a_serial(self):
        Lot = get_model("Lot")
        lot = (await Lot.create(name=f"SN-{self.tag}", product=self.serial_product.id))[0]
        lot = await Lot.filter(id=lot.id).first()
        self.assertEqual(lot.lot_type, "Serial")

    async def test_blank_dates_handed_in_are_derived(self):
        Lot = get_model("Lot")
        lot = (await Lot.create(
            name=f"LOT-B-{self.tag}", product=self.perishable.id,
            expiration_date=None, alert_date=None, removal_date=None,
        ))[0]
        lot = await Lot.filter(id=lot.id).first()
        expiry = date.today() + timedelta(days=30)
        self.assertEqual(lot.expiration_date, expiry)
        self.assertEqual(lot.removal_date, expiry - timedelta(days=5))
        self.assertEqual(lot.alert_date, expiry - timedelta(days=10))

    async def test_the_form_previews_the_same_lot(self):
        Lot = get_model("Lot")
        made = date.today() - timedelta(days=4)
        on_form = await Lot.new(
            {"name": f"LOT-F-{self.tag}", "product": self.perishable.id, "manufacturing_date": made},
            False,
        )
        on_form, changed = await on_form.trigger_ui_effects("product")
        self.assertEqual(on_form.lot_type, "Lot")
        self.assertEqual(on_form.expiration_date, made + timedelta(days=30))
        for field in ("expiration_date", "removal_date", "alert_date"):
            self.assertIn(field, changed, f"{field} derived but never reported to the browser")

    async def test_a_date_typed_off_the_carton_is_never_replaced(self):
        Lot = get_model("Lot")
        printed = date.today() + timedelta(days=7)
        on_form = await Lot.new(
            {"name": f"LOT-C-{self.tag}", "product": self.perishable.id, "expiration_date": printed},
            False,
        )
        on_form, _changed = await on_form.trigger_ui_effects("product")
        self.assertEqual(on_form.expiration_date, printed)
        self.assertEqual(on_form.removal_date, printed - timedelta(days=5))
