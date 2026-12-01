# SPDX-License-Identifier: Apache-2.0
"""
Picking a product on an invoice line must populate its taxes.

The line's `@Model.ui_effect("product")` populated description, UoM, price and account
but never taxes, so every invoice line came up untaxed until the user set the tax by
hand — while the equivalent sale-order line derived them. These drive the real form
path (`new()` + `trigger_ui_effects`), asserting both the value and that the field is
reported back to the browser.
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class TestLineProductTaxesUiEffect(InvoicingGapsTestBase):
    async def _product(self, name, sale_rate=None, purchase_rate=None):
        Product = get_model("Product")
        Tax = get_model("Tax")
        ProductVariant = get_model("ProductVariant")

        vals = {"name": name}
        product = await Product.create(**vals)

        if sale_rate is not None:
            sale_tax = await Tax.create(name=f"{name} Sale VAT", rate=sale_rate)
            await product.update(sale_taxes=[["link", [sale_tax.id]]])
        else:
            sale_tax = None
        if purchase_rate is not None:
            purchase_tax = await Tax.create(name=f"{name} Purchase VAT", rate=purchase_rate)
            await product.update(purchase_taxes=[["link", [purchase_tax.id]]])
        else:
            purchase_tax = None

        variant = await ProductVariant.filter(product=product.id).first()
        return product, variant, sale_tax, purchase_tax

    async def _contact(self, name):
        return await get_model("Contact").create(name=name)

    async def _doc(self, doc_type, name, **extra):
        """A saved document of `doc_type` on the shared invoicing fixtures."""
        journal = (
            self.purchase_journal
            if doc_type in ("Vendor Bill", "Debit Note")
            else self.sale_journal
        )
        contact = await self._contact(name)
        return await get_model("FinancialDocument").create(
            type=doc_type,
            contact=contact.id,
            journal=journal.id,
            company=self.company_a.id,
            currency=self.usd.id,
            **extra,
        )

    async def _line_after_product_pick(self, doc_type, variant):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        doc = await self._doc(doc_type, f"UiTax Contact {doc_type}")
        line = await FinancialDocumentLine.new(
            {"financial_document": doc.id, "product": variant.id}, False
        )
        return await line.trigger_ui_effects("product")

    async def test_customer_invoice_line_takes_sale_taxes(self):
        _p, variant, sale_tax, _pt = await self._product("UiTax Cust", sale_rate=20.0)

        line, changed = await self._line_after_product_pick("Customer Invoice", variant)

        self.assertEqual([t.id for t in line.taxes], [sale_tax.id])
        self.assertIn("taxes", changed, "taxes derived but never reported to the browser")

    async def test_vendor_bill_line_takes_purchase_taxes(self):
        _p, variant, sale_tax, purchase_tax = await self._product(
            "UiTax Vend", sale_rate=20.0, purchase_rate=5.0
        )

        line, _changed = await self._line_after_product_pick("Vendor Bill", variant)

        ids = [t.id for t in line.taxes]
        self.assertEqual(ids, [purchase_tax.id], "vendor bill must take purchase taxes")
        self.assertNotIn(sale_tax.id, ids)

    async def test_tax_rule_maps_the_product_tax(self):
        """The document's tax rule swaps the product's domestic tax for its export
        equivalent — the whole point of picking the customer first."""
        Tax = get_model("Tax")
        TaxRule = get_model("TaxRule")
        TaxRuleTaxMapping = get_model("TaxRuleTaxMapping")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        _p, variant, sale_tax, _pt = await self._product("UiTax Mapped", sale_rate=20.0)
        export_tax = await Tax.create(name="UiTax Export 0%", rate=0.0)

        rule = await TaxRule.create(name="UiTax Export Rule", company=self.company_a.id)
        await TaxRuleTaxMapping.create(
            tax_rule=rule.id, tax_src=sale_tax.id, tax_dest=export_tax.id
        )

        doc = await self._doc("Customer Invoice", "UiTax Mapped Contact", tax_rule=rule.id)
        line = await FinancialDocumentLine.new(
            {"financial_document": doc.id, "product": variant.id}, False
        )
        line, _changed = await line.trigger_ui_effects("product")

        self.assertEqual([t.id for t in line.taxes], [export_tax.id])

    async def test_clearing_the_product_resets_and_reports_what_it_filled_in(self):
        """Emptying the picker must take the product's derivation with it — and say so.

        The line kept the old product's description, price, account and taxes beside an
        empty picker, which is what saved and what the customer read. Asserting the
        reported set too: an in-memory reset the effect never reports back leaves the
        browser showing the stale values regardless.
        """
        _p, variant, sale_tax, _pt = await self._product("UiTax Clear", sale_rate=20.0)
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        doc = await self._doc("Customer Invoice", "UiTax Clear Contact")

        # What the browser posts when the product cell is emptied: the row as it stands,
        # with the picker null and everything the product filled in still on it.
        picked = await FinancialDocumentLine.new(
            {"financial_document": doc.id, "product": variant.id}, False
        )
        picked, _ = await picked.trigger_ui_effects("product")
        self.assertTrue(picked.description)
        self.assertTrue(picked.taxes)

        line = await FinancialDocumentLine.new(
            {
                "financial_document": doc.id,
                "product": None,
                "description": picked.description,
                "unit_price": picked.unit_price or 99.0,
                "account": picked.account.id if picked.account else None,
                "taxes": [["link", [sale_tax.id]]],
            },
            False,
        )
        line, changed = await line.trigger_ui_effects("product")

        self.assertEqual(line.description, "")
        self.assertEqual(line.unit_price, 0.0)
        self.assertIsNone(line.account)
        self.assertEqual([t.id for t in (line.taxes or [])], [])
        for field in ("description", "unit_price", "taxes"):
            self.assertIn(field, changed, f"{field} was reset but never reported to the browser")

    async def test_switching_product_drops_the_previous_tax(self):
        """Re-deriving the line must not leave the old product's tax behind."""
        _p1, taxed_variant, sale_tax, _ = await self._product("UiTax Switch A", sale_rate=20.0)
        _p2, untaxed_variant, _, _ = await self._product("UiTax Switch B")

        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        doc = await self._doc("Customer Invoice", "UiTax Switch Contact")
        line = await FinancialDocumentLine.new(
            {
                "financial_document": doc.id,
                "product": untaxed_variant.id,
                "taxes": [["link", [sale_tax.id]]],
            },
            False,
        )
        line, _changed = await line.trigger_ui_effects("product")

        self.assertEqual(
            [t.id for t in (line.taxes or [])], [], "previous product's tax survived the change"
        )
