# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Quality gate + check-generation tests (inventory binding).

Covers the inbound flow end to end:
  - a transfer that delivers to a control location carries a per-line check from the moment
    it is confirmed, and validating it puts the open checks in front of the operator
  - a mandatory Block/Quarantine check must be recorded before the goods are received
  - a failed Block check holds the goods in the control location (release refused)
  - a failed Quarantine check holds only its line back

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module quality -k "test_quality"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, AccessError, UserError, ValidationError


class TestQualityGate(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")
        QualityControlPoint = get_model("QualityControlPoint")

        self.company = await Company.create(name="QC Co")
        self.supplier_location = await Location.create(name="QC Supplier", location_type="Supplier")
        self.quality_location = await Location.create(name="QC Quality", location_type="Storage")
        self.stock_location = await Location.create(name="QC Stock", location_type="Storage")
        self.warehouse = await Warehouse.create(name="QC WH", code="QC-WH", company=self.company)

        # Receipt: Supplier -> Quality (goods arrive for inspection)
        self.receipt_type = await TransferType.create(
            name="QC Receipt", code="QC-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.quality_location,
            backorder_policy="Ask",
        )
        # Release: Quality -> Stock (the gated hop)
        self.release_type = await TransferType.create(
            name="QC Release", code="QC-REL", direction="Internal", move_type="Internal",
            warehouse=self.warehouse,
            default_source_location=self.quality_location,
            default_dest_location=self.stock_location,
            backorder_policy="Ask",
            reservation_policy="Partial",
        )

        self.product = await Product.create(name="QC Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Mandatory Block control point bound to the quality location for this product.
        self.point = await QualityControlPoint.create(
            name="Inspect QC Product",
            products=[["link", [self.product.id]]],
            control_location=self.quality_location,
            check_type="Pass-Fail",
            frequency="Every",
            is_mandatory=True,
            gate_policy="Block",
        )

    async def _receive(self, qty=10, result=None, validate=True):
        """Receive `qty` into the quality location.

        Confirming raises the checks. `result` records every open check on the receipt
        ("Pass"/"Fail") the way the inspection wizard would; `validate=False` stops at a
        confirmed receipt whose checks are still To Do (nothing has arrived yet)."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        QualityCheck = get_model("QualityCheck")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier_location, dest_location=self.quality_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=qty)
        if result:
            for check in await QualityCheck.filter(transfer=transfer.id, state="To Do").all():
                await (check.action_pass() if result == "Pass" else check.action_fail())
        if validate:
            await transfer.with_ctx(quality_checks_done=True).action_validate()
        return transfer

    async def _build_release(self, qty=10):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.release_type, warehouse=self.warehouse,
            source_location=self.quality_location, dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=qty)
        return transfer

    async def test_check_is_on_the_receipt_before_it_is_validated(self):
        """The check exists from confirmation, on the receipt — an inspector can see and
        record it before anyone validates (the issue: it used to appear only afterwards,
        and only under Quality → Quality Checks)."""
        QualityCheck = get_model("QualityCheck")
        Transfer = get_model("Transfer")
        receipt = await self._receive(10, validate=False)

        checks = await QualityCheck.filter(control_point=self.point.id).all()
        self.assertEqual(len(checks), 1)
        c = checks[0]
        self.assertEqual(c.state, "To Do")
        self.assertTrue(c.is_mandatory)
        self.assertEqual(c.gate_policy, "Block")
        self.assertEqual(c.transfer_id, receipt.id)
        self.assertEqual(c.location_id, self.quality_location.id)
        self.assertEqual(c.product_variant_id, self.variant.id)
        receipt = await Transfer.filter(id=receipt.id).first()
        self.assertEqual(receipt.quality_check_count, 1)

    async def test_validating_the_receipt_opens_the_inspection(self):
        """Validate on the arriving transfer puts its open checks in front of the operator;
        nothing is received until they are dealt with."""
        StockLevel = get_model("StockLevel")
        receipt = await self._receive(10, validate=False)

        result = await receipt.action_validate()

        self.assertIsInstance(result, dict)
        self.assertEqual(result.get("type"), "wizard")
        self.assertEqual(result.get("model"), "QualityCheckWizard")
        self.assertEqual(result["ctx"]["origin_id"], receipt.id)
        self.assertTrue(result["ctx"]["check_ids"])
        receipt = await get_model("Transfer").filter(id=receipt.id).first()
        self.assertNotEqual(receipt.state, "Done")
        self.assertIsNone(
            await StockLevel.filter(product_variant=self.variant, location=self.quality_location).first()
        )

    async def test_unrecorded_mandatory_check_refuses_the_receipt(self):
        """Closing the inspection without recording a mandatory Block check does not
        receive the goods — and says which check is missing."""
        StockLevel = get_model("StockLevel")
        QualityCheck = get_model("QualityCheck")
        receipt = await self._receive(10, validate=False)
        check = await QualityCheck.filter(transfer=receipt.id).first()

        with self.assertRaises(UserError) as caught:
            await receipt.with_ctx(quality_checks_done=True).action_validate()
        self.assertIn(check.name, str(caught.exception))

        receipt = await get_model("Transfer").filter(id=receipt.id).first()
        self.assertNotEqual(receipt.state, "Done")
        self.assertIsNone(
            await StockLevel.filter(product_variant=self.variant, location=self.quality_location).first()
        )

    async def test_wizard_finalize_receives_the_goods(self):
        """The inspection wizard's last step re-runs the validation — with the check passed,
        the receipt completes."""
        QualityCheck = get_model("QualityCheck")
        StockLevel = get_model("StockLevel")
        receipt = await self._receive(10, validate=False)
        await receipt.action_validate()
        check = await QualityCheck.filter(transfer=receipt.id).first()
        await check.action_pass()

        await receipt._quality_finalize()

        receipt = await get_model("Transfer").filter(id=receipt.id).first()
        self.assertEqual(receipt.state, "Done")
        stock = await StockLevel.filter(product_variant=self.variant, location=self.quality_location).first()
        self.assertAlmostEqual(stock.quantity, 10.0, places=2)

    async def test_a_pending_receipt_does_not_hold_stock_already_there(self):
        """A receipt raises its checks when confirmed. Those must not prompt for, or hold,
        goods that were on the shelf before it — only goods that have arrived."""
        StockLevel = get_model("StockLevel")
        await StockLevel.create(
            product_variant=self.variant, location=self.quality_location, quantity=10
        )
        await self._receive(10, validate=False)   # open Block check, nothing arrived

        transfer = await self._build_release(10)
        result = await transfer.action_validate()
        self.assertFalse(isinstance(result, dict))
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

    async def test_pass_then_release_completes(self):
        """A passed check lets the goods leave the control location with no further prompt."""
        StockLevel = get_model("StockLevel")
        await self._receive(10, result="Pass")
        transfer = await self._build_release(10)
        result = await transfer.action_validate()
        self.assertFalse(isinstance(result, dict))

        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")
        stock = await StockLevel.filter(product_variant=self.variant, location=self.stock_location).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 10.0, places=2)

    async def test_failed_goods_arrive_and_are_held(self):
        """A Fail does not refuse the receipt — the goods arrive in the control location,
        where a disposition can act on them, and nothing leaves until it does."""
        StockLevel = get_model("StockLevel")
        Transfer = get_model("Transfer")
        receipt = await self._receive(10, result="Fail")
        receipt = await Transfer.filter(id=receipt.id).first()
        self.assertEqual(receipt.state, "Done")

        transfer = await self._build_release(10)
        with self.assertRaises(UserError):
            await transfer.with_ctx(quality_checks_done=True).action_validate()

        stock = await StockLevel.filter(product_variant=self.variant, location=self.stock_location).first()
        self.assertTrue(stock is None or abs(stock.quantity) < 1e-9)
        held = await StockLevel.filter(product_variant=self.variant, location=self.quality_location).first()
        self.assertAlmostEqual(held.quantity, 10.0, places=2)
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertNotEqual(transfer.state, "Done")

    async def test_cancelled_receipt_drops_its_unstarted_checks(self):
        QualityCheck = get_model("QualityCheck")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        receipt = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier_location, dest_location=self.quality_location,
        )
        await TransferPlan.create(transfer=receipt, product_variant=self.variant, quantity=10)
        await receipt.action_confirm()
        self.assertEqual(await QualityCheck.filter(transfer=receipt.id).count(), 1)
        await receipt.action_cancel()
        self.assertEqual(await QualityCheck.filter(transfer=receipt.id).count(), 0)

    async def test_unreceived_line_drops_its_check_and_the_backorder_raises_its_own(self):
        """A partial receipt: the balance goes to a backorder, which carries its own check;
        the original keeps only checks for goods it received."""
        QualityCheck = get_model("QualityCheck")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        receipt = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier_location, dest_location=self.quality_location,
        )
        await TransferPlan.create(transfer=receipt, product_variant=self.variant, quantity=10)
        await receipt.action_confirm()
        for line in await TransferLine.filter(transfer=receipt).all():
            await line.update(done_qty=4)
        for check in await QualityCheck.filter(transfer=receipt.id).all():
            await check.action_pass()
        await receipt.with_ctx(quality_checks_done=True, create_backorder=True).action_validate()

        backorder = await Transfer.filter(backorder_of=receipt.id).first()
        self.assertIsNotNone(backorder)
        self.assertEqual(await QualityCheck.filter(transfer=receipt.id, state="Pass").count(), 1)
        self.assertEqual(await QualityCheck.filter(transfer=backorder.id, state="To Do").count(), 1)

    async def test_check_creation_runs_with_the_system_authority(self):
        """A warehouse user without Quality's manager rights confirming a receipt still gets
        the checks — the control point decides, not who confirmed."""
        QualityCheck = get_model("QualityCheck")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        QualityControlPoint = get_model("QualityControlPoint")
        # A warehouse of the operator's own company, so the receipt is theirs to confirm.
        operator = await self.role_user("inventory_user_group")
        warehouse = await Warehouse.create(
            name="QC Operator WH", code="QC-OP", company=operator.default_company_id
        )
        await warehouse.fetch_related("location_stock")
        receipt_type = await TransferType.filter(warehouse=warehouse.id, move_type="Receipt").first()
        await QualityControlPoint.create(
            name="Inspect at operator stock",
            products=[["link", [self.product.id]]],
            control_location=warehouse.location_stock,
        )
        receipt = await Transfer.create(
            transfer_type=receipt_type, warehouse=warehouse,
            source_location=self.supplier_location, dest_location=warehouse.location_stock,
        )
        await TransferPlan.create(transfer=receipt, product_variant=self.variant, quantity=3)
        async with self.act_as_role("inventory_user_group"):
            fresh = await Transfer.filter(id=receipt.id).first()
            await fresh.action_confirm()
        self.assertEqual(await QualityCheck.filter(transfer=receipt.id).count(), 1)

    async def test_blank_location_covers_warehouse_quality_location(self):
        """A point that leaves Control Location blank fires at every warehouse's Quality
        Control location — the out-of-the-box Three-Step reception, where the user never
        had to hunt down the location."""
        QualityControlPoint = get_model("QualityControlPoint")
        QualityCheck = get_model("QualityCheck")

        await self.warehouse.update(location_quality=self.quality_location)
        generic = await QualityControlPoint.create(
            name="Inspect everything at QC",
            check_type="Pass-Fail",
            frequency="Every",
            is_mandatory=True,
            gate_policy="Block",
        )

        await self._receive(10, validate=False)

        checks = await QualityCheck.filter(control_point=generic.id).all()
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0].location_id, self.quality_location.id)
        self.assertEqual(checks[0].state, "To Do")

    async def test_blank_location_does_not_fire_at_ordinary_location(self):
        """The blank fallback is scoped to Quality Control locations — an ordinary receipt
        destination generates nothing."""
        QualityControlPoint = get_model("QualityControlPoint")
        QualityCheck = get_model("QualityCheck")
        Location = get_model("Location")

        # The warehouse's QC location is elsewhere, so the receipt destination is ordinary.
        other_qc = await Location.create(name="QC Elsewhere", location_type="Storage")
        await self.warehouse.update(location_quality=other_qc)
        generic = await QualityControlPoint.create(
            name="Inspect everything at QC", check_type="Pass-Fail", frequency="Every"
        )

        await self._receive(10, validate=False)

        self.assertEqual(len(await QualityCheck.filter(control_point=generic.id).all()), 0)

    async def test_scope_filters_products_categories_and_operations(self):
        """Products and Categories are ONE question — a line matching either list is in
        scope. Operations narrow that further, and an empty list never restricts."""
        QualityControlPoint = get_model("QualityControlPoint")
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")

        category = await ProductCategory.create(name="QC Scope Category")
        other = await Product.create(name="QC Other Product", category=category)
        point = await QualityControlPoint.create(
            name="Scope probe", check_type="Pass-Fail", frequency="Every"
        )
        point = await QualityControlPoint.filter(id=point.id).prefetch_related(
            "products", "product_categories", "transfer_types"
        ).first()

        # Everything blank → every line is in scope.
        self.assertTrue(point.matches_line(self.product.id, None, self.receipt_type.id))

        # A product list alone admits its products and excludes the rest.
        await point.update(products=[["link", [self.product.id]]])
        point = await QualityControlPoint.filter(id=point.id).prefetch_related(
            "products", "product_categories", "transfer_types"
        ).first()
        self.assertTrue(point.matches_line(self.product.id, None, self.receipt_type.id))
        self.assertFalse(point.matches_line(other.id, category.id, self.receipt_type.id))

        # Adding a category ADDS to the scope rather than narrowing it.
        await point.update(product_categories=[["link", [category.id]]])
        point = await QualityControlPoint.filter(id=point.id).prefetch_related(
            "products", "product_categories", "transfer_types"
        ).first()
        self.assertTrue(point.matches_line(self.product.id, None, self.receipt_type.id))
        self.assertTrue(point.matches_line(other.id, category.id, self.receipt_type.id))

        # Operations narrow independently (AND).
        await point.update(transfer_types=[["link", [self.release_type.id]]])
        point = await QualityControlPoint.filter(id=point.id).prefetch_related(
            "products", "product_categories", "transfer_types"
        ).first()
        self.assertFalse(point.matches_line(self.product.id, None, self.receipt_type.id))
        self.assertTrue(point.matches_line(self.product.id, None, self.release_type.id))

    async def test_operation_scope_skips_a_non_matching_transfer(self):
        """A point restricted to another operation generates nothing on this receipt."""
        QualityControlPoint = get_model("QualityControlPoint")
        QualityCheck = get_model("QualityCheck")

        scoped = await QualityControlPoint.create(
            name="Deliveries only",
            control_location=self.quality_location,
            check_type="Pass-Fail",
            frequency="Every",
            transfer_types=[["link", [self.release_type.id]]],
        )

        await self._receive(10, validate=False)

        self.assertEqual(len(await QualityCheck.filter(control_point=scoped.id).all()), 0)
        # The unrestricted point on the same location still fired.
        self.assertEqual(len(await QualityCheck.filter(control_point=self.point.id).all()), 1)

    async def test_warns_when_no_chosen_transfer_type_reaches_the_location(self):
        """Checks are raised on the transfer that brings goods to the control location, so
        a point scoped to types that never deliver there fires only on a transfer sent there
        by hand. Said on the form — not refused, since that hand-made transfer is valid."""
        QualityControlPoint = get_model("QualityControlPoint")
        reaching = await QualityControlPoint.create(
            name="Receipts into QC", control_location=self.quality_location,
            transfer_types=[["link", [self.receipt_type.id]]],
        )
        elsewhere = await QualityControlPoint.create(
            name="Releases into QC", control_location=self.quality_location,
            transfer_types=[["link", [self.release_type.id]]],
        )
        reaching = await QualityControlPoint.filter(id=reaching.id).first()
        elsewhere = await QualityControlPoint.filter(id=elsewhere.id).first()
        self.assertFalse(reaching.transfer_types_unreachable)
        self.assertTrue(elsewhere.transfer_types_unreachable)
        # Blank types restrict nothing, so there is nothing to warn about.
        self.assertFalse((await QualityControlPoint.filter(id=self.point.id).first()).transfer_types_unreachable)

    async def test_check_inherits_the_control_point_definition(self):
        """A check created outside the gate generator (seed data, an import, by hand) still
        arrives with the operator's brief and the point's gate policy."""
        QualityCheck = get_model("QualityCheck")

        await self.point.update(
            instruction="Confirm the seal is intact.", gate_policy="Quarantine"
        )
        check = await QualityCheck.create(control_point=self.point.id)

        check = await QualityCheck.filter(id=check.id).first()
        self.assertEqual(check.instruction, "Confirm the seal is intact.")
        self.assertEqual(check.gate_policy, "Quarantine")
        self.assertEqual(check.check_type, "Pass-Fail")

    async def test_applies_at_states_where_the_point_fires(self):
        """`Applies At` resolves the binding for the user: the named location, the warehouse
        Quality Control locations a blank one falls back to, or an explicit "nowhere yet"."""
        QualityControlPoint = get_model("QualityControlPoint")
        Warehouse = get_model("Warehouse")

        named = await QualityControlPoint.filter(id=self.point.id).first()
        self.assertEqual(named.applies_at, self.quality_location.name)

        for warehouse in await Warehouse.filter(location_quality__isnull=False).all():
            await warehouse.update(location_quality=None)
        generic = await QualityControlPoint.create(
            name="Inspect everything at QC", check_type="Pass-Fail", frequency="Every"
        )
        generic = await QualityControlPoint.filter(id=generic.id).first()
        self.assertIn("Nowhere yet", generic.applies_at)

        # Once a warehouse has one, the same blank point resolves to it.
        await self.warehouse.update(location_quality=self.quality_location)
        resolved = await QualityControlPoint.create(
            name="Inspect everything at QC (2)", check_type="Pass-Fail", frequency="Every"
        )
        resolved = await QualityControlPoint.filter(id=resolved.id).first()
        self.assertEqual(resolved.applies_at, self.quality_location.name)

    async def test_failed_check_refuses_with_a_quality_message(self):
        """A failed Block check holds every line. Say that — the base validation would
        otherwise report "At least one line must have a done quantity", which reads as a
        data-entry mistake and never mentions quality."""
        QualityCheck = get_model("QualityCheck")
        await self._receive(10, result="Fail")
        transfer = await self._build_release(10)
        check = await QualityCheck.filter(location=self.quality_location.id, state="Fail").first()

        # The operator marks everything done again; the gate zeroes it back.
        with self.assertRaises(UserError) as caught:
            await transfer.with_ctx(
                quality_checks_done=True, skip_validate_wizard=True
            ).action_validate()

        message = str(caught.exception)
        self.assertIn(check.name, message)
        self.assertIn("quality check", message.lower())
        # It must not send a warehouse operator off to do a concession they cannot grant.
        self.assertIn("Quality Manager", message)

    async def test_overridden_check_releases_the_line(self):
        """Overriding the failed check is the documented way out — it must actually work."""
        QualityCheck = get_model("QualityCheck")
        StockLevel = get_model("StockLevel")
        await self._receive(10, result="Fail")
        transfer = await self._build_release(10)

        check = await QualityCheck.filter(location=self.quality_location.id, state="Fail").first()
        await check.update(override_reason="Cosmetic only, customer accepts.")
        async with self.act_as_role("quality_manager_group"):
            await check.action_override()

        await transfer.with_ctx(
            quality_checks_done=True, skip_validate_wizard=True
        ).action_validate()

        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")
        stock = await StockLevel.filter(
            product_variant=self.variant, location=self.stock_location
        ).first()
        self.assertAlmostEqual(stock.quantity, 10.0, places=2)

    async def test_overview_kpis(self):
        """The Quality Overview dashboard computes its KPIs (all ORM counts) without error
        and reflects the generated check and a raised alert."""
        QualityAlert = get_model("QualityAlert")
        QualityOverview = get_model("QualityOverview")
        await self._receive(10, validate=False)  # one To-Do Block check

        await QualityAlert.create(
            title="Dented casing", severity="Critical", state="New", product=self.product
        )

        kpis = await QualityOverview._compute_all_kpis(self.env)

        # One open To-Do check that is mandatory + Block → it counts as blocking release.
        self.assertGreaterEqual(kpis["checks_todo"], 1)
        self.assertGreaterEqual(kpis["blocked_gates"], 1)
        self.assertGreaterEqual(kpis["control_points"], 1)

        # The open Critical alert shows in the open + critical counts and the severity chart.
        self.assertGreaterEqual(kpis["open_alerts"], 1)
        self.assertGreaterEqual(kpis["critical_alerts"], 1)
        self.assertIn({"severity": "Critical", "Count": 1}, kpis["alerts_by_severity"])
        self.assertTrue(any(a["title"] == "Dented casing" for a in kpis["recent_alerts"]))

        # Chart + list payloads are well-formed (raw SQL path executes).
        self.assertEqual({d["state"] for d in kpis["checks_by_state"]}, {"To Do", "Pass", "Fail"})
        self.assertIsInstance(kpis["top_failing_products"], list)


    async def test_override_requires_the_quality_manager_authority(self):
        """Inspecting and granting a concession are two authorities. A warehouse operator
        records the Fail; only a Quality Manager releases it — enforced on the method, so
        hiding the button is not the only thing standing in the way."""
        QualityCheck = get_model("QualityCheck")
        await self._receive(10, validate=False)

        check = await QualityCheck.filter(location=self.quality_location.id, state="To Do").first()
        await check.action_fail()
        await check.update(override_reason="Looks fine to me.")

        async with self.act_as_role("inventory_user_group"):
            with self.assertRaises(AccessError):
                await check.action_override()

        refreshed = await QualityCheck.filter(id=check.id).first()
        self.assertFalse(refreshed.overridden)

    async def test_blocking_failure_raises_one_alert(self):
        """A mandatory Block failure stops the goods, so its disposition must be documented
        — that is the NCR. Only the blocking case, and only once."""
        QualityCheck = get_model("QualityCheck")
        QualityAlert = get_model("QualityAlert")
        await self._receive(10, validate=False)

        check = await QualityCheck.filter(location=self.quality_location.id, state="To Do").first()
        await check.action_fail()

        alerts = await QualityAlert.filter(check=check.id).all()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].state, "New")
        self.assertEqual(alerts[0].product_id, self.product.id)

        # Re-failing must not open a second one.
        await check.action_fail()
        self.assertEqual(len(await QualityAlert.filter(check=check.id).all()), 1)

    async def test_blocking_failure_from_the_wizard_raises_the_alert(self):
        """The inspection wizard is how checks are normally recorded at the gate. A blocking
        failure entered there must open the same alert as the Fail button — it used to write
        the state directly and leave the held goods with no NCR to decide them on."""
        QualityCheck = get_model("QualityCheck")
        QualityAlert = get_model("QualityAlert")
        QualityCheckWizard = get_model("QualityCheckWizard")
        await self._receive(10, validate=False)
        check = await QualityCheck.filter(control_point=self.point.id).first()

        wizard = QualityCheckWizard()
        wizard.check_id = check.id
        wizard.result = "Fail"
        wizard.note = "Seal torn"
        await wizard._persist_current()

        self.assertEqual((await QualityCheck.filter(id=check.id).first()).state, "Fail")
        alerts = await QualityAlert.filter(check=check.id).all()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].severity, "High")

    async def test_out_of_tolerance_reading_raises_the_alert(self):
        """A Measure reading scored Fail is a blocking failure like any other."""
        QualityCheck = get_model("QualityCheck")
        QualityAlert = get_model("QualityAlert")
        QualityCheckWizard = get_model("QualityCheckWizard")
        await self.point.update(check_type="Measure", tolerance_min=1.0, tolerance_max=5.0)
        await self._receive(10, validate=False)
        check = await QualityCheck.filter(control_point=self.point.id).first()

        wizard = QualityCheckWizard()
        wizard.check_id = check.id
        wizard.measured_value = 9.0
        wizard.note = ""
        await wizard._persist_current()
        self.assertEqual(len(await QualityAlert.filter(check=check.id).all()), 1)

    async def test_routine_failure_raises_no_alert(self):
        """A non-blocking failure is recorded on the check itself — opening an NCR for every
        routine reject floods a list nobody triages."""
        QualityCheck = get_model("QualityCheck")
        QualityAlert = get_model("QualityAlert")
        await self.point.update(gate_policy="Warn")
        await self._receive(10, validate=False)

        check = await QualityCheck.filter(location=self.quality_location.id, state="To Do").first()
        await check.action_fail()
        self.assertEqual(len(await QualityAlert.filter(check=check.id).all()), 0)

        # ...but the inspector can still raise one by hand.
        await check.action_raise_alert()
        self.assertEqual(len(await QualityAlert.filter(check=check.id).all()), 1)

    async def test_scrap_disposition_gives_the_failed_lot_an_exit(self):
        """Without a disposition a failed lot sits in the control location forever. Scrap
        raises a scrap order for the failed quantity, out of that location."""
        QualityCheck = get_model("QualityCheck")
        ScrapOrder = get_model("ScrapOrder")
        await self._receive(10, validate=False)

        check = await QualityCheck.filter(location=self.quality_location.id, state="To Do").first()
        await check.action_fail()
        await check.update(disposition="Scrap")
        await check.action_apply_disposition()

        scrap = await ScrapOrder.filter(product_variant=self.variant.id).first()
        self.assertIsNotNone(scrap)
        self.assertEqual(scrap.source_location_id, self.quality_location.id)
        self.assertAlmostEqual(scrap.quantity, 10.0, places=2)

    async def test_accept_disposition_passes_the_check(self):
        """Accept is the ordinary release — it routes through the same pass transition."""
        QualityCheck = get_model("QualityCheck")
        await self._receive(10, validate=False)

        check = await QualityCheck.filter(location=self.quality_location.id, state="To Do").first()
        await check.action_fail()
        await check.update(disposition="Accept")
        await check.action_apply_disposition()

        self.assertEqual((await QualityCheck.filter(id=check.id).first()).state, "Pass")

    async def test_scrap_refuses_when_the_check_has_no_location(self):
        """A check bound to an operation rather than a location (manufacturing) has no
        stock to scrap from. Refuse — letting ScrapOrder fall back to its default would
        move stock out of a warehouse location the unit was never in."""
        QualityCheck = get_model("QualityCheck")
        ScrapOrder = get_model("ScrapOrder")

        check = await QualityCheck.create(
            control_point=self.point.id,
            product=self.product.id,
            product_variant=self.variant.id,
            state="Fail",
            disposition="Scrap",
        )

        before = len(await ScrapOrder.filter(product_variant=self.variant.id).all())
        with self.assertRaises(UserError) as caught:
            await check.action_apply_disposition()
        self.assertIn("work order", str(caught.exception).lower())
        after = len(await ScrapOrder.filter(product_variant=self.variant.id).all())
        self.assertEqual(before, after, "no scrap order may be created from a guessed location")

    async def test_quarantine_holds_the_line_but_lets_the_rest_go(self):
        """Quarantine never refuses: the checked line stays behind for a disposition and the
        rest of the transfer proceeds. Block, by contrast, stops the whole transfer."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        await self.point.update(gate_policy="Quarantine")
        clean = await Product.create(name="QC Unchecked", track_inventory=True)
        clean_variant = await ProductVariant.filter(product=clean).first()

        await self._receive(10, result="Fail")
        await StockLevel.create(
            product_variant=clean_variant, location=self.quality_location, quantity=5
        )

        transfer = await Transfer.create(
            transfer_type=self.release_type, warehouse=self.warehouse,
            source_location=self.quality_location, dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=10)
        await TransferPlan.create(transfer=transfer, product_variant=clean_variant, quantity=5)
        await transfer.action_confirm()
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=line.planned_qty)

        # Quarantine does not refuse, even with the check failed.
        await transfer.with_ctx(
            quality_checks_done=True, skip_validate_wizard=True
        ).action_validate()

        moved = await StockLevel.filter(
            product_variant=clean_variant, location=self.stock_location
        ).first()
        self.assertIsNotNone(moved, "the unchecked line should have gone through")
        self.assertAlmostEqual(moved.quantity, 5.0, places=2)

        held = await StockLevel.filter(
            product_variant=self.variant, location=self.stock_location
        ).first()
        self.assertTrue(held is None or abs(held.quantity) < 1e-9,
                        "the quarantined line must stay behind")

    async def test_optional_check_is_prompted_but_never_blocks(self):
        """An optional check that is never surfaced is a row nobody actions. It is prompted
        at the gate like any other, and released regardless of the answer."""
        QualityCheck = get_model("QualityCheck")
        await self.point.update(is_mandatory=False)
        receipt = await self._receive(10, validate=False)

        # Asked on the receipt, but closing without answering still receives the goods.
        result = await receipt.action_validate()
        self.assertEqual(result.get("type"), "wizard", "optional checks must still be asked")
        await receipt.with_ctx(quality_checks_done=True).action_validate()
        self.assertEqual((await get_model("Transfer").filter(id=receipt.id).first()).state, "Done")

        # Still open, so it is offered again when the goods leave.
        transfer = await self._build_release(10)

        result = await transfer.action_validate()
        self.assertEqual(result.get("type"), "wizard", "optional checks must still be asked")
        self.assertTrue(result.get("ctx", {}).get("check_ids"))

        # Closing without answering releases the goods — optional cannot hold.
        await transfer.with_ctx(quality_checks_done=True).action_validate()
        self.assertEqual((await get_model("Transfer").filter(id=transfer.id).first()).state, "Done")
        self.assertEqual(
            (await QualityCheck.filter(control_point=self.point.id).first()).state, "To Do"
        )

    async def test_measure_point_needs_a_bound(self):
        """A Measure check with no tolerance accepts any reading — refuse to save one."""
        QualityControlPoint = get_model("QualityControlPoint")
        with self.assertRaises(ValidationError):
            await QualityControlPoint.create(
                name="Unbounded measure",
                control_location=self.quality_location,
                check_type="Measure",
                frequency="Every",
            )

    async def test_unbounded_measure_check_fails_closed(self):
        """Existing data can still carry an unbounded Measure check — evaluate it as Fail
        rather than reporting a Pass nothing was checked against."""
        QualityCheck = get_model("QualityCheck")
        check = await QualityCheck.create(
            control_point=self.point.id,
            check_type="Measure",
            product_variant=self.variant.id,
            location=self.quality_location.id,
            measured_value=999.0,
        )
        check.evaluate()
        self.assertEqual(check.state, "Fail")

    async def test_periodic_sampling_counts_across_transfers(self):
        """Sampling is per control point over time, not per line within one document. Keyed
        on the line index, "every 3rd" fired on index 0 of every transfer — so single-line
        receipts were sampled 100% of the time."""
        QualityCheck = get_model("QualityCheck")
        await self.point.update(frequency="Periodic", frequency_value=3)

        for _ in range(7):
            await self._receive(1, result="Pass")

        checks = await QualityCheck.filter(control_point=self.point.id).all()
        self.assertEqual(
            len(checks), 3,
            "seven single-line receipts at 1-in-3 must produce three checks (1st, 4th, 7th) "
            "— counting checks instead of occasions stopped it after the first",
        )

    async def test_measure_left_blank_stays_todo(self):
        """Paging past a Measure check without entering a reading is not a failure. Scoring
        it Fail also opened a non-conformance alert for a unit nobody measured."""
        QualityCheck = get_model("QualityCheck")
        QualityAlert = get_model("QualityAlert")
        QualityCheckWizard = get_model("QualityCheckWizard")

        await self.point.update(check_type="Measure", tolerance_min=1.0, tolerance_max=5.0)
        await self._receive(10, validate=False)
        check = await QualityCheck.filter(control_point=self.point.id).first()

        wizard = QualityCheckWizard()          # transient — in memory, no table
        wizard.check_id = check.id
        wizard.measured_value = None
        wizard.note = ""
        await wizard._persist_current()

        refreshed = await QualityCheck.filter(id=check.id).first()
        self.assertEqual(refreshed.state, "To Do")
        self.assertEqual(len(await QualityAlert.filter(check=check.id).all()), 0)

    async def test_measure_reading_is_evaluated_against_the_range(self):
        """A reading that is entered is still scored — the blank guard must not disable it."""
        QualityCheck = get_model("QualityCheck")
        QualityCheckWizard = get_model("QualityCheckWizard")

        await self.point.update(check_type="Measure", tolerance_min=1.0, tolerance_max=5.0)
        await self._receive(10, validate=False)
        check = await QualityCheck.filter(control_point=self.point.id).first()

        wizard = QualityCheckWizard()
        wizard.check_id = check.id
        wizard.measured_value = 9.0
        wizard.note = ""
        await wizard._persist_current()
        self.assertEqual((await QualityCheck.filter(id=check.id).first()).state, "Fail")

        wizard = QualityCheckWizard()
        wizard.check_id = check.id
        wizard.measured_value = 3.0
        wizard.note = ""
        await wizard._persist_current()
        self.assertEqual((await QualityCheck.filter(id=check.id).first()).state, "Pass")

    async def test_rework_reopens_the_check_and_counts(self):
        """Rework is the only way back from a failure — both gates re-offer To Do checks
        only, so without it a Fail is terminal unless a manager grants a concession."""
        QualityCheck = get_model("QualityCheck")
        await self._receive(10, result="Fail")

        check = await QualityCheck.filter(control_point=self.point.id).first()
        await check.update(disposition="Rework")
        await check.action_apply_disposition()

        reworked = await QualityCheck.filter(id=check.id).first()
        self.assertEqual(reworked.state, "To Do")
        self.assertEqual(reworked.rework_count, 1)

        # It is now re-offered at the gate, which a Fail never was.
        transfer = await self._build_release(10)
        result = await transfer.action_validate()
        self.assertEqual(result.get("type"), "wizard")

        # And the tally accumulates rather than resetting.
        await reworked.action_fail()
        await reworked.update(disposition="Rework")
        await reworked.action_apply_disposition()
        self.assertEqual((await QualityCheck.filter(id=check.id).first()).rework_count, 2)

    async def test_disposition_is_writable_on_a_failed_check_unelevated(self):
        """`_controlled_edits` freezes a decided check. Disposition is only ever chosen
        AFTER a failure, so freezing it made the field unusable in the one state it exists
        for — and the test suite's ambient elevate() hid that completely."""
        QualityCheck = get_model("QualityCheck")
        await self._receive(10, validate=False)
        check = await QualityCheck.filter(control_point=self.point.id).first()
        await check.action_fail()

        async with self.act_as_role("inventory_user_group"):
            fresh = await QualityCheck.filter(id=check.id).first()
            await fresh.update(disposition="Rework")
            await fresh.action_apply_disposition()

        done = await QualityCheck.filter(id=check.id).first()
        self.assertEqual(done.disposition, "Rework")
        self.assertEqual(done.state, "To Do")
        self.assertEqual(done.rework_count, 1)

    async def test_rework_retracts_a_concession(self):
        """Rework re-opens the check for a FRESH reading, so a prior override must not carry
        over — a To-Do check still flagged released is one every gate waves through, skipping
        the very re-inspection it was sent back for."""
        QualityCheck = get_model("QualityCheck")
        await self._receive(10, validate=False)
        check = await QualityCheck.filter(control_point=self.point.id).first()
        await check.action_fail()
        await check.update(override_reason="Shipped under concession")
        await check.action_override()
        self.assertTrue((await QualityCheck.filter(id=check.id).first()).overridden)

        fresh = await QualityCheck.filter(id=check.id).first()
        await fresh.action_rework()

        done = await QualityCheck.filter(id=check.id).first()
        self.assertEqual(done.state, "To Do")
        self.assertFalse(done.overridden)
        self.assertFalse(done.override_reason)
        self.assertTrue(done.blocks_release or done.state == "To Do")

    async def test_rework_only_from_a_failure(self):
        QualityCheck = get_model("QualityCheck")
        await self._receive(10, validate=False)
        check = await QualityCheck.filter(control_point=self.point.id).first()
        with self.assertRaises(UserError):
            await check.action_rework()

    async def test_inventory_is_the_only_mode_without_the_mrp_bridge(self):
        """The binding is declared, not inferred. Base knows one mechanism; `mrp_quality`
        contributes "Work Orders" via _selection_add."""
        QualityControlPoint = get_model("QualityControlPoint")
        self.assertEqual(self.point.applies_to, "Inventory")
        self.assertIn("Inventory", QualityControlPoint._fields["applies_to"].choices)


class TestQualityDemoIsLive(TestCase):
    """The demo shipped eight control points that could never fire: they carried no control
    location, and the fallback resolves to a warehouse Quality Control location which the
    Direct-reception demo warehouses do not have. A demo of a feature that cannot run once
    is worse than no demo."""

    async def test_demo_control_points_resolve_somewhere(self):
        QualityControlPoint = get_model("QualityControlPoint")
        points = await QualityControlPoint.filter(
            identifier__startswith="demo_quality_point_"
        ).prefetch_related("control_location").all()
        if not points:
            self.skipTest("database has no demo data")

        unbound = [p.name for p in points if not p.control_location_id
                   and not p.has_alternate_binding()]
        self.assertEqual(unbound, [], "every demo control point must fire somewhere")


class TestBindingModeIsolation(TestCase):
    """Switching the mode hides the other binding's fields; it must also stop them firing.
    A point saved with a control location and later switched to Work Orders would otherwise
    keep generating inventory checks, because matching is by FK."""

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        QualityControlPoint = get_model("QualityControlPoint")

        self.company = await Company.create(name="BM Co")
        self.quality_location = await Location.create(name="BM Quality", location_type="Storage")
        self.warehouse = await Warehouse.create(name="BM WH", code="BM-WH", company=self.company)
        self.product = await Product.create(name="BM Product", track_inventory=True)
        self.point = await QualityControlPoint.create(
            name="BM Point",
            control_location=self.quality_location,
            check_type="Pass-Fail",
            frequency="Every",
        )

    async def test_inventory_point_is_armed_for_inventory_only(self):
        self.assertTrue(self.point.matches_binding("Inventory"))
        self.assertFalse(self.point.matches_binding("Work Orders"))

    async def test_switching_mode_clears_the_other_binding(self):
        """The ui_effect empties the inventory fields so the form and the record agree."""
        QualityControlPoint = get_model("QualityControlPoint")
        point = await QualityControlPoint.filter(id=self.point.id).first()
        point.applies_to = "Work Orders"
        await point.apply_binding_mode()
        self.assertIsNone(point.control_location)
