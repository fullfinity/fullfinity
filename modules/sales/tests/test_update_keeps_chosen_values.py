# SPDX-License-Identifier: Apache-2.0
"""A module update keeps what somebody chose, and what was posted.

Every `-u` recomputes the module's stored computes, so a changed calculation reaches rows
written before it. Two kinds of stored value are not the recompute's to replace:

* an EDITABLE compute (`readonly=False`): once somebody has answered, the stored value IS the
  answer, and a re-derivation cannot tell it from a default;
* a record a `_controlled_edits` rule freezes: a posted invoice's totals are what its entry
  and its payments were made against.

The recompute used to re-derive both. An upgrade rehearsal (tests/upgrade_rehearsal.py) found
every existing sale order re-pointed at the default pricelist, every foreign-currency invoice
moved into the company's currency, and posted invoices given a tax their journal entries never
carried (and "paid" an amount nobody paid) — on a database that had merely been upgraded.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_update_keeps_chosen_values
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.models import Model, editable_computes
from fullfinity.engine.testing import TestCase


class TestUpdateKeepsChosenValues(TestCase):
    async def test_recompute_leaves_a_chosen_pricelist_and_currency(self):
        unique = uuid.uuid4().hex[:6]
        euro = await get_model("Currency").filter(name="EUR").include_archived().first()
        if not euro.active:
            await euro.update(active=True)
        customer = await get_model("Contact").create(
            name=f"Chosen Customer {unique}", entity_type="Company", is_customer=True)
        chosen = (await get_model("Pricelist").create(name=f"Euro list {unique}", currency=euro.id))[0]
        order = (await get_model("SaleOrder").create(contact=customer.id, pricelist=chosen.id))[0]
        self.assertEqual(order.pricelist_id, chosen.id)
        self.assertIn("pricelist", editable_computes(get_model("SaleOrder")))

        journal = await get_model("Journal").filter(type="Sale").first()
        invoice = (await get_model("FinancialDocument").create(
            type="Customer Invoice", contact=customer.id, journal=journal.id, currency=euro.id,
            exchange_rate=1.1))[0]
        self.assertEqual(invoice.currency_id, euro.id)
        self.assertIn("currency", editable_computes(get_model("FinancialDocument")))

        Module = get_model("Module")
        for identifier in ("sales", "invoicing"):
            module = await Module.filter(identifier=identifier).first()
            await module.recompute_stored_fields()

        order = await get_model("SaleOrder").filter(id=order.id).first()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(order.pricelist_id, chosen.id, "the update re-pointed the order's pricelist")
        self.assertEqual(order.currency_id, euro.id)
        self.assertEqual(invoice.currency_id, euro.id, "the update moved the invoice's currency")

    async def test_a_read_only_compute_is_still_recomputed(self):
        """The recompute still does its job for everything else: a stored compute nobody may
        write is re-derived (here a sale order's total, after its stored value is spoiled)."""
        unique = uuid.uuid4().hex[:6]
        customer = await get_model("Contact").create(
            name=f"Total Customer {unique}", entity_type="Company", is_customer=True)
        product = (await get_model("Product").create(
            name=f"Recompute Widget {unique}", sale_price=40.0, sale_allowed=True,
            track_inventory=False))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        order = (await get_model("SaleOrder").create(contact=customer.id))[0]
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", product_variant=variant.id, quantity=2,
            unit_price=40.0)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(float(order.subtotal), 80.0)
        await Model.flush()
        await self.env.conn.execute("UPDATE saleorder SET subtotal = 1 WHERE id = $1", order.id)

        module = await get_model("Module").filter(identifier="sales").first()
        await module.recompute_stored_fields()

        row = await self.env.conn.fetchrow("SELECT subtotal FROM saleorder WHERE id = $1", order.id)
        self.assertAlmostEqual(float(row["subtotal"]), 80.0)

    async def test_a_posted_document_keeps_its_figures(self):
        """A posted invoice's totals are what was posted — its entry and its payments were
        made against them — so the update re-derives a draft's and leaves a posted one's."""
        unique = uuid.uuid4().hex[:6]
        customer = await get_model("Contact").create(
            name=f"Posted Customer {unique}", entity_type="Company", is_customer=True)
        journal = await get_model("Journal").filter(type="Sale").first()
        income = await get_model("Account").resolve_role("default_income", company_id=journal.company_id)
        Doc = get_model("FinancialDocument")
        docs = []
        for _ in range(2):
            doc = (await Doc.create(type="Customer Invoice", contact=customer.id, journal=journal.id))[0]
            await doc.update(lines=[["create", {
                "description": "Service", "quantity": 1.0, "unit_price": 100.0, "account": income.id}]])
            docs.append(await Doc.filter(id=doc.id).first())
        posted, draft = docs
        await posted.post()
        await Model.flush()
        # A total an older calculation stored on each.
        await self.env.conn.execute(
            "UPDATE financialdocument SET subtotal = 99.99 WHERE id = ANY($1::bigint[])", [posted.id, draft.id])

        module = await get_model("Module").filter(identifier="invoicing").first()
        await module.recompute_stored_fields()

        rows = {r["id"]: float(r["subtotal"]) for r in await self.env.conn.fetch(
            "SELECT id, subtotal FROM financialdocument WHERE id = ANY($1::bigint[])", [posted.id, draft.id])}
        self.assertAlmostEqual(rows[posted.id], 99.99, msg="a posted invoice's figures were re-derived")
        self.assertAlmostEqual(rows[draft.id], 100.0, msg="a draft is still recomputed")
