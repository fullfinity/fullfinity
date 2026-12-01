# SPDX-License-Identifier: Apache-2.0
"""The lot/expiry/pack columns must not be dead weight on a transfer they don't apply to.

A list column is shown or hidden for the WHOLE list — there is no per-row column
visibility, and there shouldn't be (a column present on one row and absent on the next
leaves a ragged grid). Both halves of that are answered by ONE rule, on the row:

* **The mixed transfer** — some rows tracked, some not. The column stays (the tracked
  rows must be fillable) and the untracked cells mark themselves `not_applicable`.
* **The transfer that needs it nowhere** — every row not-applicable, so the grid drops
  the column outright, header and all. That is the common case: a receipt of plain goods
  must not carry two empty columns.

Both read the SAME row value (`tracking`, `use_expiration_dates`, `packaging`,
`has_packagings`), so what these tests pin is that the rows carry it and that the composed
view ships it — a reference the view doesn't request never reaches the client, where the
rule reads undefined, comes back false, and every cell silently claims to apply.

This used to be answered a second time at document level, by non-stored `has_*_lines`
booleans on Transfer that the column rules named through `_parent.`. They are gone. A flag
recomputed behind the rows can only ever lag them — a row typed in Draft did not count
until a save, which is why the rules carried `Q(_parent.state='Draft')` hedges — and a
form that holds one holds a value the server can overwrite: a ui-effect answering for a
record it could not identify reported `has_tracked_lines` False and took the lot column
off a saved receipt mid-edit. The rows always know.
"""

from fullfinity.engine.action_builder import process_views
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class LotColumnApplicabilityBase(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.company = await Company.create(name="Applicability Co")
        self.src_location = await Location.create(name="Vendor Dock", location_type="Supplier")
        self.dest_location = await Location.create(name="Applicability Stock", location_type="Storage")
        self.warehouse = await Warehouse.create(
            name="Applicability WH", code="APPL-WH", company=self.company
        )
        self.transfer_type = await TransferType.create(
            name="Applicability Receipts",
            code="APPL-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.src_location,
            default_dest_location=self.dest_location,
        )

        plain = await Product.create(
            name="Steel Bracket", track_inventory=True, tracking="None"
        )
        lotted = await Product.create(
            name="Adhesive Batch", track_inventory=True, tracking="Lot"
        )
        perishable = await Product.create(
            name="Fresh Yoghurt",
            track_inventory=True,
            tracking="Lot",
            use_expiration_dates=True,
            shelf_life_days=21,
        )
        self.plain_variant = await ProductVariant.filter(product=plain).first()
        self.lotted_variant = await ProductVariant.filter(product=lotted).first()
        self.perishable_variant = await ProductVariant.filter(product=perishable).first()

    async def _transfer_with(self, *variants):
        """A confirmed receipt carrying one demand row per given variant."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )
        for variant in variants:
            await TransferPlan.create(transfer=transfer, product_variant=variant, quantity=4)
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()


class TestRowsCarryTheirOwnApplicability(LotColumnApplicabilityBase):
    """Every column rule reads a value off the row — so the row has to hold it."""

    async def _lines_of(self, *variants):
        transfer = await self._transfer_with(*variants)
        TransferLine = get_model("TransferLine")
        return await TransferLine.filter(transfer=transfer.id).all()

    async def test_untracked_only_transfer_marks_every_row(self):
        """Every row not-applicable is what takes the columns off the grid entirely."""
        lines = await self._lines_of(self.plain_variant)

        self.assertTrue(lines, "confirming a receipt must produce operation lines")
        self.assertTrue(
            all(line.tracking == "None" for line in lines),
            "a receipt of untracked goods has no lot to record — every row must say so, "
            "which is what drops the column",
        )
        self.assertTrue(all(line.use_expiration_dates is False for line in lines))

    async def test_lot_tracked_transfer_claims_the_lot_column_only(self):
        lines = await self._lines_of(self.lotted_variant)

        self.assertTrue(any(line.tracking != "None" for line in lines))
        self.assertTrue(
            all(line.use_expiration_dates is False for line in lines),
            "lot-tracked is not the same question as perishable — expiry stays out",
        )

    async def test_perishable_transfer_claims_both(self):
        lines = await self._lines_of(self.perishable_variant)

        self.assertTrue(any(line.tracking != "None" for line in lines))
        self.assertTrue(any(line.use_expiration_dates for line in lines))

    async def test_one_tracked_line_among_many_keeps_the_column(self):
        """The mixed case: one row wanting it is what earns the column for the grid."""
        lines = await self._lines_of(self.plain_variant, self.lotted_variant)

        self.assertEqual(
            sorted(line.tracking for line in lines),
            ["Lot", "None"],
            "a single tracked row earns the column — the untracked row marks its own cell "
            "not-applicable instead",
        )

    async def test_demand_rows_answer_before_the_lines_exist(self):
        """Operation lines are created on confirm; the Demand tab is shown before that."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )
        await TransferPlan.create(
            transfer=transfer, product_variant=self.lotted_variant, quantity=4
        )

        plans = await TransferPlan.filter(transfer=transfer.id).all()
        self.assertEqual(
            [plan.tracking for plan in plans],
            ["Lot"],
            "the Demand grid has its own lot column and its own rows to ask — a draft "
            "transfer must not hide a column the user needs before it is confirmed",
        )


class TestDemandRowStampsTracking(LotColumnApplicabilityBase):
    """A demand row must know its own applicability BEFORE it is saved.

    Demand rows are added by hand in Draft, so the lot column there is deliberately not
    gated on the parent flag — the transfer can gain its first tracked product client-side.
    That leaves the per-row rule as the only signal, and it reads `tracking` off the row, so
    picking the product has to stamp it: otherwise a brand-new untracked row shows an
    inviting empty lot cell until some later save resolves the proxy.
    """

    async def _new_plan_for(self, variant):
        TransferPlan = get_model("TransferPlan")
        plan = await TransferPlan.new(
            {"product_variant": {"id": variant.id}, "quantity": 1.0}, init_mode=False
        )
        return await plan.trigger_ui_effects("product_variant")

    async def test_untracked_product_stamps_none(self):
        plan, fields = await self._new_plan_for(self.plain_variant)

        self.assertEqual(plan.tracking, "None")
        self.assertIn(
            "tracking",
            fields,
            "the client only learns the new value if the effect reports the field changed",
        )

    async def test_tracked_product_stamps_its_mode(self):
        plan, _fields = await self._new_plan_for(self.lotted_variant)

        self.assertEqual(plan.tracking, "Lot")

    async def test_new_row_serializes(self):
        """The value has to survive the trip back to the client.

        Asserted against the field list the VIEW requests — which is what the client asks
        for on every row fetch — not against the ui_effect's changed-field set. Whether an
        effect reports a non-stored `related_field` that already held the right value is an
        engine detail (the probe above shows `tracking` resolves to "None" before the effect
        even runs), and pinning it here made this test order-dependent in a full-suite run.
        What the lot cell actually needs is that the row carries the value at all.
        """
        from fullfinity.engine.utils import serialize

        _arch, view_fields = await self._processed_plan_view_fields()
        plan, _fields = await self._new_plan_for(self.plain_variant)
        result = await serialize(plan, list(view_fields))

        self.assertEqual(
            result.get("tracking"),
            "None",
            "the row rule reads this off the serialized row — absent, it evaluates against "
            "nothing and the cell claims to apply",
        )

    async def _processed_plan_view_fields(self):
        UiView = get_model("UiView")
        view = await UiView.filter(identifier="transfer_plan_list_view").first()
        return await process_views(view.arch, view_model="TransferPlan", view_type="List")


class TestApplicabilityReferencesAreRequested(LotColumnApplicabilityBase):
    """The composed view has to ship the values both levels of rule read."""

    async def _process(self, identifier, model, view_type):
        UiView = get_model("UiView")
        view = await UiView.filter(identifier=identifier).first()
        self.assertIsNotNone(view, f"{identifier} must exist")
        return await process_views(view.arch, view_model=model, view_type=view_type)

    async def test_row_rule_reference_reaches_the_line_view(self):
        _arch, fields = await self._process("transfer_line_list_view", "TransferLine", "List")

        self.assertIn(
            "tracking",
            fields,
            "`not_applicable: Q(tracking='None')` reads this off the row — absent, the rule "
            "evaluates against nothing and every cell claims to apply",
        )
        self.assertIn("use_expiration_dates", fields)

    async def test_row_rule_reference_reaches_the_demand_view(self):
        _arch, fields = await self._process("transfer_plan_list_view", "TransferPlan", "List")

        self.assertIn("tracking", fields)

    # The row aggregates that used to answer at document level what the rows answer per
    # row. Removed: a flag recomputed on save lags a row the user just typed, and a form
    # holding one holds a value a server round trip can overwrite — a ui-effect answering
    # for a record it could not identify reported one False and took a saved receipt's lot
    # column off the screen mid-edit. Neither failure raises anything.
    ROW_AGGREGATE_FLAGS = ("has_tracked_lines", "has_expiring_lines", "has_packaged_lines")

    async def test_the_document_no_longer_carries_a_row_aggregate(self):
        """Gone from the model, so nothing can gate a column on one again."""
        from fullfinity.engine.action_builder import get_action

        action = await get_action(model="Transfer")
        registry = action.get("model_registry") or {}
        for name in self.ROW_AGGREGATE_FLAGS:
            self.assertNotIn(
                name,
                registry,
                f"`{name}` answers at document level what the rows already answer per row",
            )

    def test_no_shipped_view_names_one(self):
        """Read off the YAML, not a composed view.

        A composed view has already been filtered by configuration — the lot columns are
        dropped outright on an install with lots switched off — so composing one can only
        confirm the rules it happens to still contain. The authored file is the contract.
        """
        from pathlib import Path

        views = Path(__file__).resolve().parents[1] / "views"
        offenders = [
            path.name
            for path in sorted(views.glob("*.yaml"))
            for flag in self.ROW_AGGREGATE_FLAGS
            if f"_parent.{flag}" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(
            offenders,
            [],
            "a column gated on a document-level row aggregate — ask the rows instead, "
            "with `not_applicable`, which the grid rolls up to drop the column when no "
            "row needs it",
        )

    async def test_host_fetch_accepts_the_composed_field_list(self):
        """The end of the line: these paths go straight into the record query."""
        Transfer = get_model("Transfer")
        _arch, fields = await self._process("transfer_form_view", "Transfer", "Form")

        await Transfer.filter().with_fields(*fields).first()


class TestPackColumnApplicability(LotColumnApplicabilityBase):
    """The pack columns answer the same question the lot column does, the same way.

    A product with no pack level, or a row with no pack chosen, marks its own cell rather
    than inviting an entry that cannot be made — and when every row does, the grid drops
    both columns, which is most transfers.
    """

    async def _transfer_with(self, packaging=None, quantity=4):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.plain_variant,
            quantity=quantity,
            packaging=packaging.id if packaging else None,
            packaging_qty=1.0 if packaging else 0.0,
        )
        return await Transfer.filter(id=transfer.id).first()

    async def _packaging(self):
        ProductPackaging = get_model("ProductPackaging")
        await self.plain_variant.fetch_related("product")
        return await ProductPackaging.create(
            name="Applicability Case", product=self.plain_variant.product_id, qty=4.0
        )

    async def test_every_row_unpacked_is_what_drops_the_columns(self):
        TransferPlan = get_model("TransferPlan")
        transfer = await self._transfer_with()

        plans = await TransferPlan.filter(transfer=transfer.id).all()
        self.assertTrue(plans)
        self.assertTrue(
            all(plan.packaging_id is None for plan in plans),
            "a transfer with no pack on any row must let both columns sit out",
        )

    async def test_one_packed_row_earns_the_columns(self):
        TransferPlan = get_model("TransferPlan")
        transfer = await self._transfer_with(packaging=await self._packaging())

        plans = await TransferPlan.filter(transfer=transfer.id).all()
        self.assertTrue(any(plan.packaging_id is not None for plan in plans))

    async def test_row_knows_whether_its_product_offers_a_pack(self):
        """The per-row rule reads this; without it every cell claims to apply."""
        TransferPlan = get_model("TransferPlan")

        transfer = await self._transfer_with()
        plan = await TransferPlan.filter(transfer=transfer.id).first()
        await plan.compute_has_packagings()
        self.assertFalse(plan.has_packagings, "this product has no pack level defined")

        await self._packaging()
        plan = await TransferPlan.filter(transfer=transfer.id).first()
        await plan.compute_has_packagings()
        self.assertTrue(plan.has_packagings)
