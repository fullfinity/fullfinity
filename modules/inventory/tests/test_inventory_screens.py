# SPDX-License-Identifier: Apache-2.0
"""Inventory screens say what is true: defaults, read-only trails, columns and units."""
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


def _fields_by_name(arch):
    found = {}

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "field" and node.get("name"):
                found.setdefault(node["name"], []).append(node.get("properties") or {})
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(arch)
    return found


class TestInternalTransferDefaultsToTheMainWarehouse(TestCase):
    async def test_second_warehouse_does_not_take_over_the_default(self):
        """A second warehouse's type must not win the new-transfer default.

        The lookup was an unordered "first internal type of this company", so with a
        second warehouse a new internal transfer opened in that one ("EAST: Internal
        Transfers"). The East type is given the lowest sequence here so the old lookup
        picks it deterministically.
        """
        Warehouse = get_model("Warehouse")
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")
        # The default follows the USER's company, so the test needs a user to act as.
        user = await self.role_user("inventory_user_group")
        company_id = user.default_company_id
        self.assertIsNotNone(company_id)

        main = await Warehouse.main_for_company(company_id)
        if main is None:
            main = await Warehouse.create(name="Main Test", code="MAINT", company=company_id)
        east = await Warehouse.create(name="East Test", code="EASTT", company=company_id, sequence=main.sequence)
        east_internal = await TransferType.filter(warehouse=east.id, direction="Internal").first()
        if east_internal:
            await east_internal.update(sequence=-100)

        self.assertEqual((await Warehouse.main_for_company(company_id)).id, main.id)
        async with self.act_as_role("inventory_user_group"):
            defaults = await Transfer._default_get({"direction": "Internal"})
        chosen = defaults.get("transfer_type")
        self.assertIsNotNone(chosen)
        chosen_id = chosen if isinstance(chosen, int) else chosen.id
        chosen_type = await TransferType.filter(id=chosen_id).first()
        self.assertEqual(chosen_type.warehouse_id, main.id)


class TestStockLedgerIsReadOnly(TestCase):
    async def test_ledger_action_offers_no_new(self):
        action = await get_model("WindowAction").filter(identifier="stock_ledger_action").first()
        ctx = action.action_ctx or {}
        self.assertIs(ctx.get("create"), False, "an audit trail must not be hand-created")
        self.assertIs(ctx.get("clone"), False)


class TestReceiptLinesShowNoReservation(TestCase):
    async def test_reserved_column_is_not_on_receipts(self):
        view = await get_model("UiView").filter(identifier="transfer_line_list_view").first()
        columns = _fields_by_name(view.arch)
        reserved = columns["reserved_summary"][0].get("visible", "")
        self.assertIn("move_type__neq='Receipt'", reserved)
        self.assertIn("is_return=False", reserved)
        quantity = columns["planned_qty"][0]
        self.assertIn("move_type__eq='Receipt'", quantity.get("visible", ""))
        self.assertTrue(quantity.get("readonly"))


class TestKitHidesTrackInventory(TestCase):
    async def test_track_inventory_is_hidden_not_locked_on_a_kit(self):
        UiView = get_model("UiView")
        for identifier in ("product_inventory_extension", "product_variant_form_view_inventory"):
            view = await UiView.filter(identifier=identifier).first()
            ops = [
                op for op in view.arch["operations"]
                if op.get("action") == "modify" and (op.get("target") or {}).get("field") == "track_inventory"
                and (op.get("target") or {}).get("anchor") == "type_flags"
            ]
            self.assertEqual(len(ops), 1, identifier)
            props = ops[0]["value"]["properties"]
            self.assertEqual(props.get("visible"), "Q(is_kit=False)", identifier)
            self.assertNotIn("readonly", props, identifier)


class TestQuantitiesFollowTheirUnit(TestCase):
    async def test_report_quantities_use_the_units_precision(self):
        for model, fields in (
            ("LotTraceability", ["quantity"]),
            ("InventoryAgingReport", ["quantity"]),
            ("InventoryTurnoverReport", ["quantity_on_hand", "outgoing_30", "outgoing_90"]),
            ("InventoryDeadStockReport", ["quantity"]),
        ):
            declared = get_model(model).get_fields()
            for name in fields:
                self.assertEqual(declared[name].precision, "uom__rounding", f"{model}.{name}")
                self.assertEqual(declared[name].suffix_field, "uom", f"{model}.{name}")

    async def test_running_balance_names_its_unit(self):
        self.assertEqual(get_model("StockLedger").get_fields()["running_balance"].suffix_field, "uom")
