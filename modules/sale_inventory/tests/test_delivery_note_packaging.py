# SPDX-License-Identifier: Apache-2.0
"""What the warehouse READS off a confirmed order's delivery slip.

Two things the picker acts on, both of which used to be missing from the printed slip:

- **The pack.** An order placed as "2 cases of 12" reached the demand row intact, but a
  transfer confirmed with nothing reserved (no stock yet, or reserve-on-confirm off) has
  no operation lines, and the slip's fallback branch printed the demand rows WITHOUT
  their packaging — so the slip said "24 Unit" and the picker went to the shelf for 24
  loose pieces. Reserved or not, the slip has to say cases.
- **The wording.** The sale line's own description ("ENGRAVED: …") never left the sale
  order: the demand row carried only the product name, so the one instruction that makes
  this order different from a shelf pick was invisible to the person filling it.

Driven end-to-end — a real order, `action_confirm`, then the real ReportAction rendered —
because both defects lived between the model and the template, and neither layer alone
shows them.

Run: ./fullfinity-server -c config.yaml test --module sale_inventory -k delivery_note_packaging
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.engine.testing import TestCase

ENGRAVING = "ENGRAVED: Happy Birthday Bob"


class TestDeliverySlipPacksAndWording(TestCase):
    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)
        # The pack columns are a configured capability; off, the slip prints unit counts
        # and this whole feature is deliberately absent.
        await set_param("inventory_use_packaging", "true")

    async def _order(self, stocked):
        """A confirmed order for 2 cases of 12, engraved. `stocked` decides whether the
        delivery lands on operation lines (stock reserved) or stays on demand rows."""
        Product = get_model("Product")
        product = await Product.create(
            name=f"Cased Widget {uuid.uuid4().hex[:6]}", track_inventory=True
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        packaging = await get_model("ProductPackaging").create(
            name="Case of 12", product=product.id, qty=12.0
        )

        pricelist = await get_model("Pricelist").filter(active=True).first()
        if not pricelist:
            currency = await get_model("Currency").filter().first()
            pricelist = await get_model("Pricelist").create(name="Pack List", currency=currency)
        contact = await get_model("Contact").create(name=f"Pack Customer {uuid.uuid4().hex[:6]}")
        order = await get_model("SaleOrder").create(contact=contact.id, pricelist=pricelist.id)
        await get_model("SaleOrderLine").create(
            order=order.id,
            display_type="Product",
            description=ENGRAVING,
            product_variant=variant.id,
            quantity=24,
            unit_price=10.0,
            packaging=packaging.id,
            packaging_qty=2,
        )

        if stocked:
            await order.fetch_related("warehouse")
            await get_model("StockLevel").create(
                product_variant=variant.id,
                location=order.warehouse.location_stock_id,
                quantity=1000.0,
            )

        await order.action_confirm()
        return order

    async def _slip(self, order, identifier="transfer_picking_print"):
        """A transfer document as printed, plus how many operation lines it was built from.

        Defaults to the PICKING slip — the warehouse's copy is the one the pack and the
        engraving are for. `transfer_print` (the customer's delivery note) is passed
        explicitly by the tests that check what does and does not reach the customer.
        """
        transfer = await get_model("Transfer").filter(origin=order.name).first()
        self.assertIsNotNone(transfer, "confirming the order raised no delivery")
        lines = await get_model("TransferLine").filter(transfer=transfer.id).all()
        report = await get_model("ReportAction").filter(identifier=identifier).first()
        self.assertIsNotNone(report, f"no ReportAction {identifier}")
        html, _f, _m = await generate_pdf_bytes(
            report_id=report.id, model="Transfer", instance_ids=[transfer.id], force_html=True
        )
        return html.decode(), len(lines)

    async def test_unreserved_delivery_still_prints_the_pack(self):
        """An order confirmed ahead of supply still prints a usable slip.

        A delivery's operation rows exist only for stock held, so one with no stock has
        none, and the slip prints from its demand rows — the pack has to survive that route.
        """
        order = await self._order(stocked=False)
        html, line_count = await self._slip(order)

        self.assertEqual(line_count, 0, "nothing is held, so there are no operation rows")
        self.assertIn("Case of 12", html, "the slip does not name the pack the order was placed in")
        self.assertIn("Packs", html, "no pack column, so the pick quantity reads as loose units")

    async def test_reserved_delivery_prints_the_pack(self):
        """The stocked path explodes into operation lines — same slip, same pack."""
        order = await self._order(stocked=True)
        html, line_count = await self._slip(order)

        self.assertGreaterEqual(line_count, 1, "stock was available, so lines should exist")
        self.assertIn("Case of 12", html)
        self.assertIn("Packs", html)

    async def test_unreserved_slip_prints_what_the_customer_ordered(self):
        """The sale line's own wording is the reason this pick differs from a shelf pick."""
        html, _ = await self._slip(await self._order(stocked=False))
        self.assertIn(ENGRAVING, html)

    async def test_reserved_slip_prints_what_the_customer_ordered(self):
        html, _ = await self._slip(await self._order(stocked=True))
        self.assertIn(ENGRAVING, html)

    async def test_a_line_that_only_names_the_product_stores_nothing(self):
        """A sale line's description OPENS with the product identity, so keeping it whole
        would put the product's name on every demand row a second time — and hand that
        customer-facing text to every downstream document that composes its own. Only what
        the line says BEYOND naming the product is stored, so non-empty means somebody
        actually said something."""
        TransferPlan = get_model("TransferPlan")
        order = await self._order(stocked=False)
        line = await get_model("SaleOrderLine").filter(order=order.id, display_type="Product").first()
        variant = await get_model("ProductVariant").filter(id=line.product_variant_id).first()
        await variant.get_display_name()

        # Exactly what on_product_change writes for a product with no sales description.
        self.assertIsNone(await TransferPlan.demand_description(variant.display_name, variant))
        # And the identity is stripped off the front of one that does say something.
        self.assertEqual(
            await TransferPlan.demand_description(f"{variant.display_name}\nHand-finished", variant),
            "Hand-finished",
        )

    async def test_demand_row_carries_pack_and_wording(self):
        """The model half, independent of the template: what confirm actually stored."""
        order = await self._order(stocked=False)
        transfer = await get_model("Transfer").filter(origin=order.name).first()
        plan = await get_model("TransferPlan").filter(transfer=transfer.id).first()

        self.assertEqual(plan.description, ENGRAVING)
        self.assertIsNotNone(plan.packaging_id)
        self.assertAlmostEqual(plan.packaging_qty, 2.0, places=2)

    async def test_operation_line_inherits_both_from_its_demand(self):
        order = await self._order(stocked=True)
        transfer = await get_model("Transfer").filter(origin=order.name).first()
        line = await get_model("TransferLine").filter(transfer=transfer.id).first()

        self.assertEqual(line.description, ENGRAVING)
        self.assertIsNotNone(line.packaging_id, "the pack did not survive the explosion into lines")
        self.assertAlmostEqual(line.packaging_qty, 2.0, places=2)

    async def test_pack_survives_confirm_without_reservation(self):
        """`inventory_auto_reserve_on_confirm` off confirms without reserving; the rows
        Reserve Stock makes later must still carry the pack and the order's wording."""
        await set_param("inventory_auto_reserve_on_confirm", "false")
        try:
            order = await self._order(stocked=True)
        finally:
            await set_param("inventory_auto_reserve_on_confirm", "true")

        transfer = await get_model("Transfer").filter(origin=order.name).first()
        # The setting is stored as the text "false"; read raw, it never equalled False and
        # the order reserved its stock with the switch off (#384). Nothing held, no rows.
        self.assertIsNone(
            await get_model("TransferLine").filter(transfer=transfer.id).first(),
            "Auto-Reserve was switched off, yet stock was reserved",
        )

        await transfer.reserve_available_stock()
        line = await get_model("TransferLine").filter(transfer=transfer.id).first()
        self.assertIsNotNone(line.reservation_id)
        self.assertIsNotNone(line.packaging_id, "the pack was dropped on the deferred-reservation path")
        self.assertEqual(line.description, ENGRAVING)


class TestTheTwoTransferDocuments(TestCase):
    """The picking slip and the delivery note are separate documents because their readers
    are. What makes the split real is what each one WITHHOLDS, so that is what is asserted —
    a delivery note that still printed `MCW/Stock` would pass every content check above."""

    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

    async def _outbound_transfer(self):
        warehouse = await get_model("Warehouse").filter().first()
        if not warehouse:
            self.skipTest("no warehouse in this install")
        transfer_type = (
            await get_model("TransferType")
            .filter(direction="Outbound", warehouse=warehouse.id)
            .first()
        ) or await get_model("TransferType").filter(direction="Outbound").first()
        if not transfer_type:
            self.skipTest("no outbound transfer type in this install")
        contact = (await get_model("Contact").create(name=f"Doc Customer {uuid.uuid4().hex[:6]}"))[0]
        return (
            await get_model("Transfer").create(
                transfer_type=transfer_type.id,
                warehouse=warehouse.id,
                contact=contact.id,
            )
        )[0]

    async def _render(self, identifier, transfer):
        report = await get_model("ReportAction").filter(identifier=identifier).first()
        self.assertIsNotNone(report, f"no ReportAction {identifier}")
        html, _f, _m = await generate_pdf_bytes(
            report_id=report.id, model="Transfer", instance_ids=[transfer.id], force_html=True
        )
        return html.decode()

    async def test_the_delivery_note_does_not_print_our_warehouse(self):
        transfer = await self._outbound_transfer()
        html = await self._render("transfer_print", transfer)

        self.assertIn("Delivery Slip", html)
        self.assertNotIn("Locations", html, "internal location block on a customer document")
        self.assertNotIn("Warehouse", html, "our warehouse named on a customer document")
        self.assertNotIn("Demand", html, "the picker's demand-vs-done pair on a customer document")

    async def test_the_picking_slip_is_the_one_that_prints_the_warehouse(self):
        transfer = await self._outbound_transfer()
        html = await self._render("transfer_picking_print", transfer)

        self.assertIn("Picking Slip", html)
        self.assertIn("Locations", html)
        self.assertIn("Demand", html, "the picker needs the demand-vs-done pair")
        self.assertIn("Picked", html, "no tick column, so there is nothing to work from")

    async def test_each_document_declares_which_transfers_it_is_for(self):
        """The conditions ARE the split — without them both documents appear on every
        transfer and an internal shelf-to-shelf move is offered a customer delivery note."""
        conditions = {
            action.identifier: action.visible
            for action in await get_model("ReportAction")
            .filter(identifier__in=[
                "transfer_print",
                "transfer_receipt_print",
                "transfer_picking_print",
                "transfer_receipt_checklist_print",
            ])
            .all()
        }
        self.assertEqual(conditions.get("transfer_print"), "Q(transfer_type__direction='Outbound')")
        self.assertEqual(conditions.get("transfer_receipt_print"), "Q(transfer_type__direction='Inbound')")
        self.assertEqual(
            conditions.get("transfer_picking_print"),
            "Q(transfer_type__direction__in=['Outbound', 'Internal'])",
        )
        self.assertEqual(
            conditions.get("transfer_receipt_checklist_print"),
            "Q(transfer_type__direction='Inbound')",
        )
