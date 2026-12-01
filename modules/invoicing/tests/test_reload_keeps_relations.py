# SPDX-License-Identifier: Apache-2.0
"""A relation reloaded because its rows were written keeps the relations loaded beneath it.

Posting loads an invoice's lines with their taxes, then saves a line that had no account,
then a later check fetches `lines__product`. The save makes `lines` stale, so that fetch
reloads the lines — and the fresh lines came back without their taxes, so the next check
refused to read them ("'taxes' ... was not loaded"). An Indian invoice (HSN codes required)
to a line with no account could not be posted at all.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_reload_keeps_relations
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class ReloadKeepsRelationsTest(InvoicingGapsTestBase):
    async def test_a_reload_after_a_save_keeps_the_lines_taxes(self):
        product = (await get_model("Product").create(name="Widget", sale_taxes=[["link", [self.tax_10.id]]]))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        customer = (await get_model("Contact").create(name="Customer", is_customer=True))[0]
        FinancialDocument = get_model("FinancialDocument")
        document = (await FinancialDocument.create(
            type="Customer Invoice", contact=customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30),
        ))[0]
        await document.update(lines=[["create", {
            "description": "Widget", "quantity": 1.0, "unit_price": 100.0, "product": variant.id,
        }]])
        document = await FinancialDocument.filter(id=document.id).first()
        await document.fetch_related("lines", "lines__taxes")
        line = document.lines[0]
        line.description = "Widget (edited)"
        await line.save()
        await document.fetch_related("lines__product")
        self.assertEqual([tax.id for tax in document.lines[0].taxes], [self.tax_10.id])
        self.assertEqual(document.lines[0].description, "Widget (edited)")
