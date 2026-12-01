# SPDX-License-Identifier: Apache-2.0
"""Expiry dates must be PRODUCED, not just consumed.

The expiry chain downstream — FEFO removal, the expired-lot block on validation, the
scrap suggestion, the "expiring soon" widget — all read `Lot.expiration_date`. These
tests cover the other half: that a lot is actually born carrying those dates, by every
route a lot comes into existence (the form, a receipt, a manufacturing order), so the
downstream half has something to read.
"""
from datetime import date, timedelta

from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.testing import TestCase


class TestShelfLifeDerivation(TestCase):
    """Lot.create derives the dates from the product's shelf life."""

    async def setUp(self):
        Product = get_model("Product")

        self.product = await Product.create(
            name="Yoghurt",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=True,
            shelf_life_days=30,
            removal_lead_days=5,
            alert_lead_days=10,
        )
        # Same tracking, expiry switched off — the toggle has to actually gate.
        self.untracked_expiry_product = await Product.create(
            name="Bolts",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=False,
            shelf_life_days=30,
        )

    async def test_dates_derived_from_shelf_life(self):
        Lot = get_model("Lot")
        lot = await Lot.create(name="YOG-001", product=self.product)

        expected_expiry = date.today() + timedelta(days=30)
        self.assertEqual(lot.expiration_date, expected_expiry)
        self.assertEqual(lot.removal_date, expected_expiry - timedelta(days=5))
        self.assertEqual(lot.alert_date, expected_expiry - timedelta(days=10))

    async def test_manufacturing_date_starts_the_clock(self):
        """A known production date beats "today" as the start of the shelf life."""
        Lot = get_model("Lot")
        made_on = date.today() - timedelta(days=10)
        lot = await Lot.create(name="YOG-002", product=self.product, manufacturing_date=made_on)

        self.assertEqual(lot.expiration_date, made_on + timedelta(days=30))

    async def test_explicit_expiry_wins_over_shelf_life(self):
        """The date printed on the carton beats the product's estimate."""
        Lot = get_model("Lot")
        printed = date.today() + timedelta(days=12)
        lot = await Lot.create(name="YOG-003", product=self.product, expiration_date=printed)

        self.assertEqual(lot.expiration_date, printed)
        # The leads still apply — they are relative to whatever the expiry ended up being.
        self.assertEqual(lot.removal_date, printed - timedelta(days=5))
        self.assertEqual(lot.alert_date, printed - timedelta(days=10))

    async def test_explicit_alert_and_removal_are_not_overwritten(self):
        Lot = get_model("Lot")
        alert = date.today() + timedelta(days=1)
        removal = date.today() + timedelta(days=2)
        lot = await Lot.create(
            name="YOG-004", product=self.product, alert_date=alert, removal_date=removal
        )

        self.assertEqual(lot.alert_date, alert)
        self.assertEqual(lot.removal_date, removal)

    async def test_expiry_toggle_off_derives_nothing(self):
        """`use_expiration_dates` is the switch — a shelf life alone must not stamp dates."""
        Lot = get_model("Lot")
        lot = await Lot.create(name="BOLT-001", product=self.untracked_expiry_product)

        self.assertIsNone(lot.expiration_date)
        self.assertIsNone(lot.removal_date)
        self.assertIsNone(lot.alert_date)

    async def test_no_shelf_life_leaves_dates_for_manual_entry(self):
        """Expiry tracked but no duration configured: blank, and no error."""
        Product = get_model("Product")
        Lot = get_model("Lot")
        product = await Product.create(
            name="Vaccine",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=True,
        )

        lot = await Lot.create(name="VAC-001", product=product)
        self.assertIsNone(lot.expiration_date)

    async def test_zero_alert_lead_leaves_the_default_window(self):
        """No alert lead means the 30-day `expires_soon` fallback stays in charge."""
        Product = get_model("Product")
        Lot = get_model("Lot")
        product = await Product.create(
            name="Cheese",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=True,
            shelf_life_days=90,
        )

        lot = await Lot.create(name="CHE-001", product=product)
        self.assertIsNone(lot.alert_date)
        # Zero removal lead is a real value, not "unset" — remove it the day it expires.
        self.assertEqual(lot.removal_date, lot.expiration_date)

    async def test_derived_dates_feed_the_expiry_state(self):
        """The point of stamping the dates: downstream computes now have data."""
        Product = get_model("Product")
        Lot = get_model("Lot")
        product = await Product.create(
            name="Milk",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=True,
            shelf_life_days=7,
        )

        lot = await Lot.create(name="MLK-001", product=product)
        fresh = await Lot.filter(id=lot.id).first()
        self.assertFalse(fresh.is_expired)
        self.assertTrue(fresh.expires_soon)


class TestShelfLifeValidation(TestCase):
    """A shelf-life setup that cannot describe a real window is refused."""

    async def test_negative_shelf_life_rejected(self):
        Product = get_model("Product")
        with self.assertRaises(ValidationError):
            await Product.create(
                name="Bad Shelf Life", tracking="Lot", use_expiration_dates=True,
                shelf_life_days=-1,
            )

    async def test_lead_longer_than_shelf_life_rejected(self):
        """A lot cannot be due for removal before it was made."""
        Product = get_model("Product")
        with self.assertRaises(ValidationError):
            await Product.create(
                name="Bad Lead", tracking="Lot", use_expiration_dates=True,
                shelf_life_days=10, removal_lead_days=30,
            )


class TestReceiptStampsExpiry(TestCase):
    """The reported bug: a lot named on a receipt line came out with blank dates."""

    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.company = await Company.create(name="Expiry Receipt Co")
        self.warehouse = await Warehouse.create(
            name="Expiry WH",
            code="EXP-WH",
            company=self.company,
            reception_steps="Two-Step",
            delivery_steps="Direct",
        )
        self.product = await Product.create(
            name="Perishable Widget",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=True,
            shelf_life_days=60,
            removal_lead_days=7,
            alert_lead_days=14,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def _receive(self, lot_name, **line_vals):
        """Run a two-step receipt through to Done, returning the resolved Lot."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        Lot = get_model("Lot")

        receipt_type = await TransferType.filter(
            move_type="Receipt", warehouse=self.warehouse
        ).first()
        if not receipt_type:
            self.skipTest("receipt transfer type not found")

        await self.warehouse.fetch_related("location_input")
        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        receipt = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_loc,
            dest_location=self.warehouse.location_input,
        )
        await TransferPlan.create(
            transfer=receipt, product_variant=self.variant, quantity=10
        )
        await receipt.action_confirm()

        for line in await TransferLine.filter(transfer=receipt).all():
            await line.update(done_qty=line.planned_qty, lot_name=lot_name, **line_vals)
        await receipt.action_validate()

        return receipt, await Lot.filter(name=lot_name, product=self.product).first()

    async def test_lot_named_on_receipt_gets_its_dates(self):
        _, lot = await self._receive("RCPT-LOT-001")

        self.assertIsNotNone(lot, "Receipt should have minted the lot")
        expected_expiry = date.today() + timedelta(days=60)
        self.assertEqual(lot.expiration_date, expected_expiry)
        self.assertEqual(lot.removal_date, expected_expiry - timedelta(days=7))
        self.assertEqual(lot.alert_date, expected_expiry - timedelta(days=14))

    async def test_expiry_entered_on_the_line_wins(self):
        """What the operator read off the carton beats the shelf-life estimate."""
        printed = date.today() + timedelta(days=20)
        _, lot = await self._receive("RCPT-LOT-002", lot_expiration_date=printed)

        self.assertEqual(lot.expiration_date, printed)
        self.assertEqual(lot.removal_date, printed - timedelta(days=7))

    async def test_production_date_on_the_line_starts_the_clock(self):
        made_on = date.today() - timedelta(days=15)
        _, lot = await self._receive("RCPT-LOT-003", lot_manufacturing_date=made_on)

        self.assertEqual(lot.manufacturing_date, made_on)
        self.assertEqual(lot.expiration_date, made_on + timedelta(days=60))

    async def test_second_receipt_fills_blanks_but_never_rewrites(self):
        """A lot that already moved keeps the expiry FEFO has been reading."""
        Lot = get_model("Lot")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        # A product with expiry tracked but no shelf life, so the first receipt leaves
        # the dates blank and the second one has something to fill.
        manual = await Product.create(
            name="Manual Expiry Widget",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=True,
        )
        self.product = manual
        self.variant = await ProductVariant.filter(product=manual).first()

        _, lot = await self._receive("RCPT-LOT-004")
        self.assertIsNone(lot.expiration_date)

        filled = date.today() + timedelta(days=45)
        _, lot = await self._receive("RCPT-LOT-004", lot_expiration_date=filled)
        self.assertEqual(lot.expiration_date, filled)

        # A later receipt claiming a different date must not move it.
        _, lot = await self._receive(
            "RCPT-LOT-004", lot_expiration_date=date.today() + timedelta(days=90)
        )
        self.assertEqual(lot.expiration_date, filled)

    async def test_dates_survive_the_downstream_leg_of_a_two_step_receipt(self):
        """The reported flow end to end: receipt → internal transfer → stock."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        receipt, lot = await self._receive("RCPT-LOT-005")

        downstream = await Transfer.filter(origin_transfer=receipt).first()
        self.assertIsNotNone(downstream, "Two-step receipt should raise a downstream transfer")

        for line in await TransferLine.filter(transfer=downstream).all():
            await line.update(done_qty=line.planned_qty)
        await downstream.action_validate()

        fresh = await Lot.filter(id=lot.id).first()
        self.assertEqual(fresh.expiration_date, date.today() + timedelta(days=60))


class TestReceiptDateColumnsRender(TestCase):
    """The date columns must actually reach the operator.

    An embedded list resolves a column `visible:` rule that mentions `_parent.` exactly
    once, at column level, against an EMPTY row — so any per-row clause in that same
    expression evaluates against no data, returns false, and silently removes the whole
    column. The fields were on the receipt and still invisible, with nothing to show for
    it in any log. These tests pin the shape that renders.
    """

    def _line_columns(self, arch):
        found = {}

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "field" and node.get("name"):
                    found[node["name"]] = node.get("properties") or {}
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(arch)
        return found

    async def test_date_columns_gate_only_on_parent_fields(self):
        UiView = get_model("UiView")
        view = await UiView.filter(identifier="transfer_line_list_view").first()
        self.assertIsNotNone(view, "transfer_line_list_view should be installed")

        columns = self._line_columns(view.arch)
        for name in ("lot_expiration_date", "lot_manufacturing_date"):
            self.assertIn(name, columns, f"{name} must be a column on the receipt lines")
            rule = columns[name].get("visible")
            self.assertIsInstance(rule, str, f"{name} should carry a visible rule")
            self.assertIn("_parent.", rule)
            # Every Q( in the rule must open on a _parent. reference. A bare row field
            # here is the bug: it silently deletes the column.
            for clause in rule.split("Q(")[1:]:
                self.assertTrue(
                    clause.lstrip().startswith("_parent."),
                    f"{name}'s visible rule mixes a per-row field into a _parent. rule "
                    f"({rule!r}) — the column will vanish. Gate per-row on `readonly`.",
                )

    async def test_expiry_proxy_is_loaded_for_per_row_gating(self):
        """The per-row rules read the product's toggle through a proxy on the line."""
        UiView = get_model("UiView")
        view = await UiView.filter(identifier="transfer_line_list_view").first()
        columns = self._line_columns(view.arch)

        self.assertIn("use_expiration_dates", columns)
        self.assertFalse(columns["use_expiration_dates"].get("visible"))
        self.assertIn("use_expiration_dates", columns["lot_expiration_date"].get("readonly", ""))

    async def test_proxy_fields_are_declared_on_the_line(self):
        """A M2O serializes as {id, name}, so the line needs its own resolved copies."""
        TransferLine = get_model("TransferLine")
        self.assertIn("use_expiration_dates", TransferLine._fields)
        self.assertIn("tracking", TransferLine._fields)


class TestNonExpiryProductIgnoresEnteredDates(TestCase):
    """A column is shown for the whole list, so a stray date must not stick."""

    async def test_entered_date_ignored_for_a_product_without_expiry(self):
        Product = get_model("Product")
        Lot = get_model("Lot")

        product = await Product.create(
            name="Plain Bolts", track_inventory=True, tracking="Lot",
            use_expiration_dates=False,
        )
        # Lot.create is the single stamping seam — it must refuse to derive here.
        lot = await Lot.create(name="PLAIN-001", product=product)
        self.assertIsNone(lot.expiration_date)
        self.assertIsNone(lot.removal_date)


class TestShelfLifeMirrorsOnVariant(TestCase):
    """Shelf life reaches the variant, and stays in step with the template.

    A stock user works on the variant, not the template, so a setting they cannot see
    there reads as one that isn't set. These fields mirror via `related_field` (the same
    route `tracking` and `use_expiration_dates` take) rather than through
    `_single_variant_sync_pairs`, which by construction skips related fields — so the
    pairing is proven here rather than assumed.
    """

    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        self.product = await Product.create(
            name="Mirrored Yoghurt",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=True,
            shelf_life_days=21,
            removal_lead_days=3,
            alert_lead_days=7,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def test_related_fields_are_excluded_from_the_sync_pairs(self):
        """They must NOT be in `_single_variant_sync_pairs` — that set is for stored
        columns that would otherwise drift. A related field already reads through."""
        Product = get_model("Product")
        mirrored = Product._mirrored_variant_fields()
        for name in ("shelf_life_days", "removal_lead_days", "alert_lead_days"):
            self.assertNotIn(
                name, mirrored,
                f"{name} is a related_field — it must not also be copied by the "
                "single-variant sync, or the two mechanisms would fight.",
            )

    async def test_variant_reads_the_templates_shelf_life(self):
        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(id=self.variant.id).first()
        self.assertEqual(variant.shelf_life_days, 21)
        self.assertEqual(variant.removal_lead_days, 3)
        self.assertEqual(variant.alert_lead_days, 7)

    async def test_template_edit_shows_on_the_variant(self):
        ProductVariant = get_model("ProductVariant")
        await self.product.update(shelf_life_days=45)
        variant = await ProductVariant.filter(id=self.variant.id).first()
        self.assertEqual(variant.shelf_life_days, 45)

    async def test_variant_edit_writes_back_to_the_template(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(id=self.variant.id).first()
        await variant.update(shelf_life_days=90)
        template = await Product.filter(id=self.product.id).first()
        self.assertEqual(template.shelf_life_days, 90)

    async def test_lot_created_from_a_variant_uses_the_mirrored_shelf_life(self):
        """The end that matters: a lot minted for this variant's product gets dates."""
        Lot = get_model("Lot")
        lot = await Lot.create(name="MIRROR-001", product=self.product)
        expected = date.today() + timedelta(days=21)
        self.assertEqual(lot.expiration_date, expected)
        self.assertEqual(lot.removal_date, expected - timedelta(days=3))
        self.assertEqual(lot.alert_date, expected - timedelta(days=7))


class TestVariantFormExposesShelfLife(TestCase):
    """The reported gap: the fields existed on the model but not on the variant form."""

    async def test_variant_form_carries_the_shelf_life_fields(self):
        # Inventory contributes these through its inheriting view, not the base form.
        UiView = get_model("UiView")
        view = await UiView.filter(identifier="product_variant_form_view_inventory").first()
        if not view:
            self.skipTest("product_variant_form_view_inventory not installed")

        names = set()

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "field" and node.get("name"):
                    names.add(node["name"])
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(view.arch)
        for field in ("use_expiration_dates", "shelf_life_days",
                      "removal_lead_days", "alert_lead_days"):
            self.assertIn(field, names, f"{field} must be editable on the variant form")


class TestUntrackedProductRejectsLot(TestCase):
    """A lot number on an untracked product was accepted, then silently dropped."""

    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")

        self.company = await Company.create(name="Untracked Lot Co")
        self.warehouse = await Warehouse.create(
            name="Untracked WH", code="UNTRK-WH", company=self.company,
        )
        self.untracked = await Product.create(
            name="Plain Widget", track_inventory=True, tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.untracked).first()

        # A line needs its parent transfer — `transfer` is NOT NULL.
        transfer_type = await TransferType.filter(
            move_type="Internal", warehouse=self.warehouse
        ).first()
        if not transfer_type:
            self.skipTest("internal transfer type not found")
        await self.warehouse.fetch_related("location_stock")
        self.transfer = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            source_location=self.warehouse.location_stock,
            dest_location=self.warehouse.location_stock,
        )

    async def test_lot_name_on_an_untracked_product_is_refused(self):
        """Loud, not silent: the entry is rejected at save, not dropped at validation."""
        TransferLine = get_model("TransferLine")
        with self.assertRaises(UserError):
            await TransferLine.create(
                transfer=self.transfer,
                product_variant=self.variant,
                planned_qty=1,
                lot_name="SHOULD-NOT-STICK",
            )

    async def test_untracked_line_without_a_lot_is_fine(self):
        TransferLine = get_model("TransferLine")
        line = await TransferLine.create(
            transfer=self.transfer, product_variant=self.variant, planned_qty=1
        )
        self.assertIsNotNone(line.id)
        # An unset Char reads back as "", not None — which is also why the validator's
        # `self.lot or self.lot_name` test correctly treats a blank entry as absent.
        self.assertFalse(line.lot_name)

    async def test_tracking_proxy_reaches_the_line(self):
        """The per-row readonly rule needs the product's tracking mode ON the row."""
        TransferLine = get_model("TransferLine")
        self.assertIn("tracking", TransferLine._fields)
        line = await TransferLine.create(
            transfer=self.transfer, product_variant=self.variant, planned_qty=1
        )
        fresh = await TransferLine.filter(id=line.id).first()
        self.assertEqual(fresh.tracking, "None")

    async def test_lot_columns_are_readonly_for_an_untracked_row(self):
        """The view must carry the per-row gate, not just the backend refusal."""
        UiView = get_model("UiView")
        view = await UiView.filter(identifier="transfer_line_list_view").first()

        found = {}

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "field" and node.get("name"):
                    found[node["name"]] = node.get("properties") or {}
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(view.arch)
        self.assertIn("tracking", found, "the tracking proxy must be loaded on the line list")
        for name in ("lot", "lot_name"):
            self.assertIn("tracking", found[name].get("readonly", ""),
                          f"{name} must be readonly when the product is untracked")


class TestExpiryAlerts(TestCase):
    """The daily expiry-alert job: one to-do per lot with stock left that reached its
    alert date, for the configured person — raised once, and again only if re-dated."""

    async def setUp(self):
        from fullfinity.engine.base import as_company

        self.as_company = as_company
        self.company = await get_model("Company").create(name="Expiry Alert Co")
        self.warehouse = await get_model("Warehouse").create(
            name="Expiry Alert WH", code="EXA", company=self.company
        )
        await self.warehouse.fetch_related("location_stock")
        self.product = await get_model("Product").create(
            name="Expiry Alert Yoghurt", track_inventory=True, tracking="Lot"
        )
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()
        self.user = (await get_model("User").create(
            name="Expiry Watcher", email="expiry.watcher@example.com"
        ))[0]
        with as_company(self.company.id):
            config = await get_model("Configuration").new({"inventory_expiry_alert_user": self.user.id})
            await config.action_save()

    async def _lot(self, name, alert_in_days, qty=5):
        today = date.today()
        lot = await get_model("Lot").create(
            name=name, product=self.product.id, lot_type="Lot",
            alert_date=today + timedelta(days=alert_in_days),
            expiration_date=today + timedelta(days=alert_in_days + 10),
        )
        if qty:
            await get_model("StockLevel").update_quantity(
                product_variant=self.variant, location=self.warehouse.location_stock,
                quantity_change=qty, lot=lot,
            )
        return lot

    async def _alerts(self, lot):
        return await get_model("Activity").filter(model="Lot", record=lot.id).all()

    async def test_alert_raised_once_for_a_lot_past_its_alert_date(self):
        due = await self._lot("EXA-DUE", alert_in_days=-1)
        await get_model("Lot").run_expiry_alerts()
        await get_model("Lot").run_expiry_alerts()  # a second run raises nothing new
        alerts = await self._alerts(due)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].assigned_to_id, self.user.id)
        self.assertEqual(alerts[0].deadline, due.expiration_date)
        self.assertIn("EXA-DUE", alerts[0].name)

    async def test_no_alert_before_the_alert_date_or_without_stock(self):
        later = await self._lot("EXA-LATER", alert_in_days=5)
        empty = await self._lot("EXA-EMPTY", alert_in_days=-1, qty=0)
        await get_model("Lot").run_expiry_alerts()
        self.assertEqual(await self._alerts(later), [])
        self.assertEqual(await self._alerts(empty), [])

    async def test_redating_a_lot_raises_a_new_alert(self):
        due = await self._lot("EXA-REDATE", alert_in_days=-1)
        await get_model("Lot").run_expiry_alerts()
        await due.update(expiration_date=due.expiration_date + timedelta(days=7))
        await get_model("Lot").run_expiry_alerts()
        self.assertEqual(len(await self._alerts(due)), 2)
