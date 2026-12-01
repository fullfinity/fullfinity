# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Competitive tendering: fan a requirement out to vendors as RFQs, then award."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestPurchaseTender(TestCase):
    async def _fixture(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        currency = await Currency.filter(name="USD").first() or await Currency.create(name="USD", symbol="$", rounding=0.01)
        company = await Company.create(name="Tender Co", currency=currency)
        # Reachable by email: sending the tender emails each vendor its RFQ.
        v1 = await Contact.create(name="Vendor Alpha", is_vendor=True, email="alpha@vendor.example")
        v2 = await Contact.create(name="Vendor Beta", is_vendor=True, email="beta@vendor.example")
        p1 = await Product.create(name="Widget A", track_inventory=False)
        p2 = await Product.create(name="Widget B", track_inventory=False)
        var1 = await ProductVariant.filter(product=p1).first()
        var2 = await ProductVariant.filter(product=p2).first()
        return dict(currency=currency, company=company, v1=v1, v2=v2, var1=var1, var2=var2)

    async def _tender(self, fx, lines, vendors):
        Tender = get_model("Tender")
        TenderLine = get_model("TenderLine")
        TenderVendor = get_model("TenderVendor")
        tender = await Tender.create(company=fx["company"], currency=fx["currency"])
        line_recs = []
        for variant, qty in lines:
            line_recs.append(await TenderLine.create(tender=tender, product_variant=variant, quantity=qty))
        vendor_recs = []
        for vendor in vendors:
            vendor_recs.append(await TenderVendor.create(tender=tender, vendor=vendor))
        return tender, line_recs, vendor_recs

    async def test_send_fans_out_one_rfq_per_vendor(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"], fx["v2"]]
        )
        await tender.action_send()

        tender = await get_model("Tender").filter(id=tender.id).first()
        self.assertEqual(tender.state, "Sent")
        for tv in vendors:
            tv = await get_model("TenderVendor").filter(id=tv.id).prefetch_related("rfq").first()
            self.assertIsNotNone(tv.rfq)
            self.assertEqual(tv.status, "Sent")
            await tv.rfq.fetch_related("lines")
            # Emailed to the vendor, so the RFQ is Sent — not merely created.
            self.assertEqual(tv.rfq.state, "Sent")
            self.assertEqual(len([l for l in tv.rfq.lines if l.display_type == "Product"]), 2)
            self.assertEqual(tv.rfq.tender_id, tender.id)
            mails = await get_model("Message").filter(model="PurchaseOrder", document=tv.rfq.id).all()
            self.assertTrue(mails, "the RFQ was never emailed to the vendor")

    async def test_the_tender_counts_and_opens_its_rfqs(self):
        fx = await self._fixture()
        tender, _lines, _vendors = await self._tender(fx, [(fx["var1"], 10)], [fx["v1"], fx["v2"]])
        await tender.action_send()
        tender = await get_model("Tender").filter(id=tender.id).first()
        self.assertEqual(tender.rfq_count, 2)
        self.assertTrue(await tender.action_view_rfqs())

    async def test_a_vendor_with_no_email_keeps_its_rfq_unsent(self):
        fx = await self._fixture()
        silent = await get_model("Contact").create(name="Vendor Silent", is_vendor=True)
        tender, _lines, vendors = await self._tender(fx, [(fx["var1"], 10)], [fx["v1"], silent])
        result = await tender.action_send()

        reached = await get_model("TenderVendor").filter(id=vendors[0].id).prefetch_related("rfq").first()
        unreached = await get_model("TenderVendor").filter(id=vendors[1].id).prefetch_related("rfq").first()
        self.assertEqual(reached.status, "Sent")
        self.assertEqual(unreached.status, "Invited")
        self.assertEqual(unreached.rfq.state, "RFQ")
        self.assertEqual(result["color"], "orange")
        self.assertIn("Vendor Silent", result["message"])

    async def test_award_all_confirms_winner_cancels_losers(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"], fx["v2"]]
        )
        await tender.action_send()
        await self._quote(vendors[0], {fx["var1"].id: 4.0, fx["var2"].id: 9.0})

        # Award everything to vendor 1.
        for line in lines:
            await line.update(awarded_vendor=vendors[0].id)
        await tender.action_award()

        tender = await get_model("Tender").filter(id=tender.id).first()
        self.assertEqual(tender.state, "Awarded")
        tv1 = await get_model("TenderVendor").filter(id=vendors[0].id).prefetch_related("rfq").first()
        tv2 = await get_model("TenderVendor").filter(id=vendors[1].id).prefetch_related("rfq").first()
        self.assertEqual(tv1.status, "Awarded")
        self.assertEqual(tv1.rfq.state, "Purchase Order")
        self.assertEqual(tv2.status, "Lost")
        self.assertEqual(tv2.rfq.state, "Cancelled")

    async def test_line_split_award(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"], fx["v2"]]
        )
        await tender.action_send()
        await self._quote(vendors[0], {fx["var1"].id: 4.0})
        await self._quote(vendors[1], {fx["var2"].id: 9.0})

        # Line 1 -> vendor 1, line 2 -> vendor 2.
        await lines[0].update(awarded_vendor=vendors[0].id)
        await lines[1].update(awarded_vendor=vendors[1].id)
        await tender.action_award()

        tv1 = await get_model("TenderVendor").filter(id=vendors[0].id).prefetch_related("rfq").first()
        tv2 = await get_model("TenderVendor").filter(id=vendors[1].id).prefetch_related("rfq").first()
        self.assertEqual(tv1.rfq.state, "Purchase Order")
        self.assertEqual(tv2.rfq.state, "Purchase Order")
        # Each winning PO keeps only its awarded line.
        await tv1.rfq.fetch_related("lines", "lines__product_variant")
        await tv2.rfq.fetch_related("lines", "lines__product_variant")
        v1_variants = {l.product_variant_id for l in tv1.rfq.lines if l.display_type == "Product"}
        v2_variants = {l.product_variant_id for l in tv2.rfq.lines if l.display_type == "Product"}
        self.assertEqual(v1_variants, {fx["var1"].id})
        self.assertEqual(v2_variants, {fx["var2"].id})

    async def test_start_tender_from_requisition(self):
        """A requisition can seed a tender from its lines (the enterprise exit)."""
        fx = await self._fixture()
        PurchaseRequisition = get_model("PurchaseRequisition")
        PurchaseRequisitionLine = get_model("PurchaseRequisitionLine")
        req = await PurchaseRequisition.create(name="REQ-TEN", company=fx["company"], currency=fx["currency"])
        await PurchaseRequisitionLine.create(requisition=req, product_variant=fx["var1"], quantity=8)

        action = await req.action_start_tender()
        Tender = get_model("Tender")
        tender = await Tender.filter(requisition=req.id).prefetch_related("lines").first()
        self.assertIsNotNone(tender)
        self.assertEqual(len(tender.lines), 1)
        self.assertEqual(tender.lines[0].quantity, 8)

    async def test_award_requires_all_lines_assigned(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"], fx["v2"]]
        )
        await tender.action_send()
        await lines[0].update(awarded_vendor=vendors[0].id)  # leave line 2 unassigned
        with self.assertRaises(UserError):
            await tender.action_award()

    async def _quote(self, tv, prices):
        """Enter the vendor's quoted unit prices on their RFQ, keyed by variant."""
        tv = await get_model("TenderVendor").filter(id=tv.id).prefetch_related("rfq").first()
        await tv.rfq.fetch_related("lines")
        for line in tv.rfq.lines:
            if line.product_variant_id in prices:
                await line.update(unit_price=prices[line.product_variant_id])

    async def test_award_as_blanket_agreement(self):
        """The winning quotes become a confirmed agreement; no RFQ is bought outright."""
        from datetime import date, timedelta

        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"], fx["v2"]]
        )
        valid_to = date.today() + timedelta(days=180)
        await tender.update(award_as="Blanket Agreement", agreement_valid_to=valid_to)
        await tender.action_send()
        await self._quote(vendors[0], {fx["var1"].id: 4.0, fx["var2"].id: 9.0})
        for line in lines:
            await line.update(awarded_vendor=vendors[0].id)
        await tender.action_award()

        tender = await get_model("Tender").filter(id=tender.id).first()
        self.assertEqual(tender.state, "Awarded")
        self.assertEqual(tender.agreement_count, 1)

        agreement = await get_model("PurchaseAgreement").filter(tender=tender.id).prefetch_related("lines").first()
        self.assertEqual(agreement.state, "Confirmed")
        self.assertEqual(agreement.vendor_id, fx["v1"].id)
        self.assertEqual(agreement.date_end, valid_to)
        agreed = {l.product_variant_id: (l.quantity, l.unit_price) for l in agreement.lines}
        self.assertEqual(agreed, {fx["var1"].id: (10, 4.0), fx["var2"].id: (5, 9.0)})

        # Every RFQ is cancelled — the winner's quote lives on the agreement instead.
        tv1 = await get_model("TenderVendor").filter(id=vendors[0].id).prefetch_related("rfq").first()
        tv2 = await get_model("TenderVendor").filter(id=vendors[1].id).prefetch_related("rfq").first()
        self.assertEqual(tv1.status, "Awarded")
        self.assertEqual(tv1.rfq.state, "Cancelled")
        self.assertEqual(tv2.status, "Lost")
        self.assertEqual(tv2.rfq.state, "Cancelled")

    async def test_award_as_agreement_needs_quoted_prices(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(fx, [(fx["var1"], 10)], [fx["v1"]])
        await tender.update(award_as="Blanket Agreement")
        await tender.action_send()
        await lines[0].update(awarded_vendor=vendors[0].id)
        with self.assertRaises(UserError):
            await tender.action_award()  # vendor never quoted a price

    async def test_award_as_orders_needs_quoted_prices(self):
        """Confirming an RFQ at a price of zero is a purchase order for nothing — the
        Purchase Orders award refuses it exactly as the agreement award does."""
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(fx, [(fx["var1"], 10)], [fx["v1"], fx["v2"]])
        await tender.action_send()
        await lines[0].update(awarded_vendor=vendors[0].id)
        with self.assertRaises(UserError):
            await tender.action_award()
        tv1 = await get_model("TenderVendor").filter(id=vendors[0].id).prefetch_related("rfq").first()
        # Still the RFQ that was emailed — the refused award confirmed nothing.
        self.assertEqual(tv1.rfq.state, "Sent")

    async def test_pricing_the_rfq_marks_the_vendor_quoted(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"]]
        )
        await tender.action_send()
        TenderVendor = get_model("TenderVendor")

        await self._quote(vendors[0], {fx["var1"].id: 4.0})
        self.assertEqual((await TenderVendor.filter(id=vendors[0].id).first()).status, "Sent")

        await self._quote(vendors[0], {fx["var2"].id: 9.0})
        tv = await TenderVendor.filter(id=vendors[0].id).first()
        self.assertEqual(tv.status, "Quoted")
        await tv.hydrate_calculated_fields(only_fields={"quoted_total"})
        self.assertAlmostEqual(tv.quoted_total, 10 * 4.0 + 5 * 9.0, places=2)

    async def test_declined_vendor_is_withdrawn_and_cannot_win(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(fx, [(fx["var1"], 10)], [fx["v1"], fx["v2"]])
        await tender.action_send()
        await self._quote(vendors[0], {fx["var1"].id: 4.0})
        await lines[0].update(awarded_vendor=vendors[1].id)

        tv2 = await get_model("TenderVendor").filter(id=vendors[1].id).first()
        await tv2.action_decline()
        tv2 = await get_model("TenderVendor").filter(id=vendors[1].id).prefetch_related("rfq").first()
        self.assertEqual(tv2.status, "Declined")
        self.assertEqual(tv2.rfq.state, "Cancelled")
        line = await get_model("TenderLine").filter(id=lines[0].id).first()
        self.assertIsNone(line.awarded_vendor_id)

        await lines[0].update(awarded_vendor=vendors[0].id)
        await tender.action_award()
        tv2 = await get_model("TenderVendor").filter(id=vendors[1].id).first()
        self.assertEqual(tv2.status, "Declined")

    async def test_a_sent_tender_can_be_sent_to_newly_invited_vendors(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(fx, [(fx["var1"], 10)], [fx["v1"]])
        await tender.action_send()
        late = await get_model("TenderVendor").create(tender=tender, vendor=fx["v2"])
        tender = await get_model("Tender").filter(id=tender.id).first()
        await tender.action_send()
        late = await get_model("TenderVendor").filter(id=late.id).first()
        self.assertIsNotNone(late.rfq_id)

    async def _rfq_product_lines(self, tv):
        tv = await get_model("TenderVendor").filter(id=tv.id).prefetch_related("rfq").first()
        lines = await get_model("PurchaseOrderLine").filter(order=tv.rfq_id, display_type="Product").all()
        return tv, lines

    async def test_a_line_added_after_sending_reaches_every_open_rfq(self):
        """The requirement changed after it went out: every RFQ still with a vendor asks for
        the new line, the vendors are told the requirement changed, the award waits for the
        re-send, and the re-send reaches only them."""
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(fx, [(fx["var1"], 10)], [fx["v1"], fx["v2"]])
        await tender.action_send()
        await self._quote(vendors[0], {fx["var1"].id: 4.0})

        added = (await get_model("TenderLine").create(tender=tender, product_variant=fx["var2"], quantity=5))[0]

        for tv in vendors:
            tv, rlines = await self._rfq_product_lines(tv)
            self.assertEqual(tv.status, "Revised")
            new = [l for l in rlines if l.tender_line_id == added.id]
            self.assertEqual(len(new), 1)
            self.assertEqual((new[0].product_variant_id, new[0].quantity, new[0].unit_price), (fx["var2"].id, 5, 0.0))
        tender = await get_model("Tender").filter(id=tender.id).first()
        self.assertEqual(tender.revised_count, 2)

        await lines[0].update(awarded_vendor=vendors[0].id)
        await added.update(awarded_vendor=vendors[0].id)
        await self._quote(vendors[0], {fx["var2"].id: 9.0})
        with self.assertRaises(UserError) as caught:
            await tender.action_award()
        self.assertIn("Send the tender again", str(caught.exception))

        before = await get_model("Message").filter(model="PurchaseOrder").count()
        result = await tender.action_send()
        self.assertIn("changed requirement to 2 vendors", result["message"])
        self.assertEqual(await get_model("Message").filter(model="PurchaseOrder").count(), before + 2)
        TenderVendor = get_model("TenderVendor")
        # Vendor 1 priced the new line too, so they have quoted all of it; vendor 2 has not.
        self.assertEqual((await TenderVendor.filter(id=vendors[0].id).first()).status, "Quoted")
        self.assertEqual((await TenderVendor.filter(id=vendors[1].id).first()).status, "Sent")

        # Nothing changed since: sending again reaches nobody.
        before = await get_model("Message").filter(model="PurchaseOrder").count()
        await tender.action_send()
        self.assertEqual(await get_model("Message").filter(model="PurchaseOrder").count(), before)

        await tender.action_award()
        tv1, rlines = await self._rfq_product_lines(vendors[0])
        self.assertEqual(tv1.rfq.state, "Purchase Order")
        self.assertEqual(sorted((l.product_variant_id, l.unit_price) for l in rlines),
                         sorted([(fx["var1"].id, 4.0), (fx["var2"].id, 9.0)]))

    async def test_a_changed_or_dropped_line_changes_the_open_rfqs(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"], fx["v2"]]
        )
        await tender.action_send()
        await self._quote(vendors[0], {fx["var1"].id: 4.0, fx["var2"].id: 9.0})
        declined = await get_model("TenderVendor").filter(id=vendors[1].id).first()
        await declined.action_decline()

        await lines[0].update(quantity=12)
        tv, rlines = await self._rfq_product_lines(vendors[0])
        self.assertEqual(tv.status, "Revised")
        by_line = {l.tender_line_id: l for l in rlines}
        # The quantity follows; the vendor's price stands until they change it.
        self.assertEqual((by_line[lines[0].id].quantity, by_line[lines[0].id].unit_price), (12, 4.0))

        await lines[1].delete()
        tv, rlines = await self._rfq_product_lines(vendors[0])
        self.assertEqual([l.tender_line_id for l in rlines], [lines[0].id])
        # A declined vendor's cancelled RFQ is left as it was.
        _tv, cancelled = await self._rfq_product_lines(vendors[1])
        self.assertEqual(len(cancelled), 2)

        # Writes that change nothing a vendor is asked for leave the bid alone.
        await tender.action_send()
        await lines[0].update(target_price=3.5, awarded_vendor=vendors[0].id)
        self.assertEqual((await get_model("TenderVendor").filter(id=vendors[0].id).first()).status, "Quoted")

    async def test_a_draft_tenders_lines_are_sent_as_they_stand(self):
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(fx, [(fx["var1"], 10)], [fx["v1"]])
        await lines[0].update(quantity=7)
        await tender.action_send()
        tv, rlines = await self._rfq_product_lines(vendors[0])
        self.assertEqual(tv.status, "Sent")
        self.assertEqual([(l.tender_line_id, l.quantity) for l in rlines], [(lines[0].id, 7)])

    async def test_two_lines_for_one_product_are_quoted_and_awarded_apart(self):
        """Two requirement lines may name the same product (two grades, two deliveries).
        Each RFQ line answers one of them, so each is priced and awarded on its own."""
        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var1"], 3)], [fx["v1"], fx["v2"]]
        )
        await tender.action_send()
        for tv, prices in ((vendors[0], (4.0, 0.0)), (vendors[1], (0.0, 6.0))):
            _tv, rlines = await self._rfq_product_lines(tv)
            by_line = {l.tender_line_id: l for l in rlines}
            for line, price in zip(lines, prices):
                if price:
                    await by_line[line.id].update(unit_price=price)
        await lines[0].update(awarded_vendor=vendors[0].id)
        await lines[1].update(awarded_vendor=vendors[1].id)
        await tender.action_award()
        for tv, line, price in ((vendors[0], lines[0], 4.0), (vendors[1], lines[1], 6.0)):
            _tv, rlines = await self._rfq_product_lines(tv)
            self.assertEqual([(l.tender_line_id, l.unit_price) for l in rlines], [(line.id, price)])

    async def test_ledger_data_3_links_existing_rfq_lines_to_their_requirement(self):
        from fullfinity.enterprise.purchase_tender.migrations import rfq_lines_name_their_tender_line
        from fullfinity.engine.context import env_ctx

        fx = await self._fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5), (fx["var1"], 2)], [fx["v1"]]
        )
        await tender.action_send()
        _tv, rlines = await self._rfq_product_lines(vendors[0])
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        # As an RFQ raised before the link existed.
        await PurchaseOrderLine.update(rlines, tender_line=None)

        await rfq_lines_name_their_tender_line(env_ctx.get())

        _tv, rlines = await self._rfq_product_lines(vendors[0])
        self.assertEqual(sorted(l.tender_line_id for l in rlines), sorted(l.id for l in lines))
        for rline in rlines:
            line = next(l for l in lines if l.id == rline.tender_line_id)
            self.assertEqual(rline.product_variant_id, line.product_variant_id)

    async def test_a_line_names_and_measures_its_product_on_every_path(self):
        """Raised through the API with only the product: described and measured as the
        form would have it; a typed description stands until the product changes; the
        form follows a product change live."""
        fx = await self._fixture()
        tender, lines, _ = await self._tender(fx, [(fx["var1"], 3)], [])
        line = await get_model("TenderLine").filter(id=lines[0].id).first()
        await fx["var1"].fetch_related("product", "product__uom")
        self.assertTrue(line.description)
        self.assertEqual(line.uom_id, fx["var1"].product.uom.id)

        typed = (await get_model("TenderLine").create(
            tender=tender, product_variant=fx["var1"], quantity=1, description="Grade A only",
        ))[0]
        self.assertEqual(typed.description, "Grade A only")
        await typed.update(product_variant=fx["var2"].id)
        typed = await get_model("TenderLine").filter(id=typed.id).first()
        self.assertNotEqual(typed.description, "Grade A only")

        on_form = await get_model("TenderLine").new(
            {"id": line.id, "tender": tender.id, "quantity": 3, "product_variant": None}, False
        )
        on_form, _changed = await on_form.trigger_ui_effects("product_variant")
        self.assertEqual(on_form.description, "")
        self.assertIsNone(on_form.uom)

    async def test_a_buyer_opens_an_awarded_tender_whose_rfqs_they_cannot_see(self):
        """A buyer sees only their own purchase orders, so a tender someone else ran is
        shown with its RFQs as labels. Its vendor rows still show each quote's total — a
        compute, which reads the real RFQs. It used to read the label-only rescue rows
        instead, and opening the tender failed on "'subtotal' was not selected"."""
        from fullfinity.engine.action_builder import process_views
        from fullfinity.engine.api.api import build_record_payload
        from fullfinity.engine.base import get_user_company
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.reports import convert_to_serializable, to_dict

        fx = await self._fixture()
        fx["company"] = await get_user_company(await self.role_user("purchase_user_group"))
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"], fx["v2"]]
        )
        await tender.action_send()
        await self._quote(vendors[0], {fx["var1"].id: 4.0, fx["var2"].id: 9.0})
        await self._quote(vendors[1], {fx["var1"].id: 5.0, fx["var2"].id: 9.5})
        for line in lines:
            await line.update(awarded_vendor=vendors[0].id)
        await tender.action_award()

        view = await get_model("UiView").filter(model="Tender", type="Form").order_by("priority ASC", "id ASC").first()
        _arch, fields = await process_views(view.arch, view_model="Tender", view_type="Form")
        # The buyer's request starts cold, as a new request does: nothing it reads is
        # already sitting in memory from the award above.
        env_ctx.get().reset_identity_map()
        async with self.act_as_role("purchase_user_group"):
            payload = convert_to_serializable(to_dict(
                await build_record_payload("Tender", tender.id, list(fields))
            ))

        rows = {row["id"]: row for row in payload["vendors"]}
        self.assertAlmostEqual(rows[vendors[0].id]["quoted_total"], 10 * 4.0 + 5 * 9.0, places=2)
        self.assertAlmostEqual(rows[vendors[1].id]["quoted_total"], 10 * 5.0 + 5 * 9.5, places=2)
        # The RFQs stay labels for a buyer who may not open them: reading the real rows
        # for the compute must not hand their other columns to the form.
        for row in rows.values():
            self.assertNotIn("subtotal", row["rfq"])


class TestTenderControlledEdits(TestCase):
    """The closed-tender and settled-bid freezes (`Tender._controlled_edits`,
    `TenderVendor._controlled_edits`), run as a real purchasing manager — the harness's ambient elevate()
    lifts them. A closed tender and a settled bid refuse an edit; the award and the cancel,
    which write vendor statuses as they settle each bid, still run for that role."""

    _tender = TestPurchaseTender._tender
    _quote = TestPurchaseTender._quote

    async def _buyer_fixture(self):
        from fullfinity.engine.base import get_user_company

        fx = await TestPurchaseTender._fixture(self)
        # The role reads its own company's tenders.
        fx["company"] = await get_user_company(await self.role_user("purchase_manager_group"))
        return fx

    async def test_award_settles_every_bid_and_closes_the_tender(self):
        fx = await self._buyer_fixture()
        tender, lines, vendors = await self._tender(
            fx, [(fx["var1"], 10), (fx["var2"], 5)], [fx["v1"], fx["v2"]]
        )
        await tender.action_send()
        await self._quote(vendors[0], {fx["var1"].id: 4.0, fx["var2"].id: 9.0})
        for line in lines:
            await line.update(awarded_vendor=vendors[0].id)
        tender = await get_model("Tender").filter(id=tender.id).first()

        async with self.act_as_role("purchase_manager_group"):
            await tender.action_award()

        Tender = get_model("Tender")
        TenderVendor = get_model("TenderVendor")
        tender = await Tender.filter(id=tender.id).first()
        self.assertEqual(tender.state, "Awarded")
        winner = await TenderVendor.filter(id=vendors[0].id).first()
        loser = await TenderVendor.filter(id=vendors[1].id).first()
        self.assertEqual(winner.status, "Awarded")
        self.assertEqual(loser.status, "Lost")

        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("purchase_manager_group"):
                await tender.update(notes="Changed after the award")
        self.assertIn("This tender is closed", str(caught.exception))

        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("purchase_manager_group"):
                await loser.update(lead_time_days=3)
        self.assertIn("This bid is settled", str(caught.exception))

    async def test_cancel_settles_open_bids(self):
        fx = await self._buyer_fixture()
        tender, _lines, vendors = await self._tender(fx, [(fx["var1"], 4)], [fx["v1"], fx["v2"]])
        await tender.action_send()
        tender = await get_model("Tender").filter(id=tender.id).first()

        async with self.act_as_role("purchase_manager_group"):
            await tender.action_cancel()

        TenderVendor = get_model("TenderVendor")
        tender = await get_model("Tender").filter(id=tender.id).first()
        self.assertEqual(tender.state, "Cancelled")
        for tv in vendors:
            tv = await TenderVendor.filter(id=tv.id).first()
            self.assertEqual(tv.status, "Lost")
            self.assertEqual(tv.tender_state, "Cancelled")

    async def test_an_open_bid_on_a_cancelled_tender_is_settled(self):
        """A vendor invited but never sent an RFQ keeps its status when the tender is
        cancelled — the tender's own state is what settles that bid."""
        fx = await self._buyer_fixture()
        tender, _lines, vendors = await self._tender(fx, [(fx["var1"], 4)], [fx["v1"]])
        tender = await get_model("Tender").filter(id=tender.id).first()
        await tender.action_cancel()
        tv = await get_model("TenderVendor").filter(id=vendors[0].id).first()
        self.assertEqual(tv.status, "Invited")

        with self.assertRaises(UserError):
            async with self.act_as_role("purchase_manager_group"):
                await tv.update(notes="Too late")

    async def test_sending_skips_a_vendor_who_declined_beforehand(self):
        """A vendor who declined before the tender went out is settled; sending must not
        raise them an RFQ (and flip them back to Sent) — nor fail the send for the rest."""
        fx = await self._buyer_fixture()
        tender, _lines, vendors = await self._tender(fx, [(fx["var1"], 4)], [fx["v1"], fx["v2"]])
        TenderVendor = get_model("TenderVendor")
        declined = await TenderVendor.filter(id=vendors[1].id).first()
        await declined.action_decline()
        tender = await get_model("Tender").filter(id=tender.id).first()

        async with self.act_as_role("purchase_manager_group"):
            await tender.action_send()

        declined = await TenderVendor.filter(id=vendors[1].id).first()
        self.assertEqual(declined.status, "Declined")
        self.assertIsNone(declined.rfq_id)
        invited = await TenderVendor.filter(id=vendors[0].id).first()
        self.assertEqual(invited.status, "Sent")
