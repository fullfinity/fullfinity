# SPDX-License-Identifier: Apache-2.0
"""Landed costs leave with the goods, and are booked in the company's currency.

A landed cost was written as a value-only layer nothing ever consumed: under FIFO the last
unit left at its receipt cost and the landed cost stayed in inventory against zero units. A
cost entered in a foreign currency reached the general ledger translated and the cost ledger
untranslated.

Goods held at a standard cost never absorb a landed cost: their stock stays at the standard
and the charge is a purchase price variance. It used to be folded in on top of the standard,
so standard-costed stock silently carried actual cost.

Run with:
    ./fullfinity-server -c config.yaml test --module landed_cost -k test_landed_cost_valuation
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, elevate


class LandedCostValuationBase(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        CompanyConfig = get_model("CompanyConfig")

        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        self.company = await Company.create(name="LCV Co")
        await self.company.update(currency=self.currency.id)

        self.valuation = await Account.create(name="LCV Valuation", code="LCV-VAL", type="Current Assets")
        self.grir = await Account.create(name="LCV GRNI", code="LCV-GRIR", type="Current Liability")
        self.cogs = await Account.create(name="LCV COGS", code="LCV-COGS", type="Expense")
        self.adjustment = await Account.create(name="LCV Adjustment", code="LCV-ADJ", type="Expense")
        self.freight = await Account.create(name="LCV Freight", code="LCV-FRT", type="Current Liability")
        self.ppv = await Account.create(name="LCV Price Variance", code="LCV-PPV", type="Cost of Revenue")
        for account in (self.valuation, self.grir, self.cogs, self.adjustment, self.freight, self.ppv):
            await account.update(companies=[["link", self.company.id]])
        # The company's Key Account for the role, as a user maps it.
        await get_model("AccountRoleMapping").set_account("purchase_price_variance", self.ppv, self.company.id)

        sequence = await Sequence.create(name="LCV Seq", prefix="LCV-", next_number=1, size=5)
        self.journal = await Journal.create(
            name="LCV Inventory Journal", type="Miscellaneous",
            company=self.company.id, currency=self.currency.id, numbering_sequence=sequence.id,
        )
        await CompanyConfig.set_value("inventory_journal", self.journal.id, self.company.id)
        await CompanyConfig.set_value("perpetual_inventory", True, self.company.id)

        self.supplier_loc = await Location.create(name="LCV Supplier", location_type="Supplier")
        self.customer_loc = await Location.create(name="LCV Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="LCV WH", code="LCV", company=self.company)
        await self.warehouse.fetch_related("location_stock")
        self.stock_loc = self.warehouse.location_stock
        self.receipt_type = await get_model("TransferType").filter(
            code="LCV-IN", warehouse=self.warehouse
        ).first()

    async def _variant(self, method, cost=10.0, name=None):
        ProductCategory = get_model("ProductCategory")
        Product = get_model("Product")
        category = await ProductCategory.create(name=f"LCV {name or method}", costing_method=method)
        await category.update(
            stock_valuation_account=self.valuation.id, grni_account=self.grir.id,
            stock_adjustment_account=self.adjustment.id, expense_account=self.cogs.id,
        )
        product = await Product.create(
            name=f"LCV {name or method} item", track_inventory=True, tracking="None",
            category=category.id, cost_price=cost,
        )
        self.variant = await get_model("ProductVariant").filter(product=product).first()
        return self.variant

    async def _receive(self, qty, unit_cost, variant=None, transfer=None):
        if transfer is None:
            transfer = await get_model("Transfer").create(
                transfer_type=self.receipt_type, warehouse=self.warehouse,
                source_location=self.supplier_loc, dest_location=self.stock_loc,
            )
        await get_model("TransferMove").record(
            product_variant=variant or self.variant, quantity=qty, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=unit_cost,
            transfer=transfer,
        )
        return transfer

    async def _ship(self, qty, variant=None):
        await get_model("TransferMove").record(
            product_variant=variant or self.variant, quantity=qty, source_location=self.stock_loc,
            dest_location=self.customer_loc, move_type="Delivery",
        )

    async def _landed_cost(self, receipt, amount, currency=None):
        LandedCost = get_model("LandedCost")
        LandedCostLine = get_model("LandedCostLine")
        lc = await LandedCost.create(company=self.company, applies_to="Receipts", currency=currency or self.currency)
        await lc.update(transfers=[["link", receipt.id]])
        await LandedCostLine.create(
            landed_cost=lc.id, description="Freight", amount=amount,
            split_method="By Value", account=self.freight.id,
        )
        await lc.action_validate()
        return lc

    async def _gl(self, account):
        JournalEntryLine = get_model("JournalEntryLine")
        lines = await JournalEntryLine.filter(account=account.id).prefetch_related("entry").all()
        return round(
            sum(line.debit - line.credit for line in lines if line.entry and line.entry.state == "Posted"), 2
        )

    async def _sub(self, variant=None):
        rows = await get_model("CostLayer").filter(
            product_variant=variant or self.variant, company=self.company
        ).values_list("total_cost", "remaining_qty").all()
        return (
            round(sum(float(r[0] or 0) for r in rows), 2),
            round(sum(float(r[1] or 0) for r in rows), 3),
        )

    async def _open_value(self, variant=None):
        """Σ remaining value of the variant's open layers — what its stock is carried at."""
        rows = await get_model("CostLayer").filter(
            product_variant=variant or self.variant, company=self.company, remaining_qty__gt=0
        ).values_list("remaining_value", flat=True).all()
        return round(sum(float(v or 0) for v in rows), 2)


class TestLandedCostValuation(LandedCostValuationBase):
    async def test_fifo_landed_cost_leaves_with_the_last_unit(self):
        await self._variant("FIFO")
        receipt = await self._receive(10, 10.0)
        await self._landed_cost(receipt, 50.0)
        self.assertEqual(await self._gl(self.valuation), 150.0)
        self.assertEqual(await self._sub(), (150.0, 10.0))

        await self._ship(10)

        self.assertEqual(await self._sub(), (0.0, 0.0))
        self.assertEqual(await self._gl(self.valuation), 0.0)
        self.assertEqual(await self._gl(self.cogs), 150.0)

    async def test_landed_cost_on_goods_already_sold_is_cost_of_sales(self):
        await self._variant("FIFO")
        receipt = await self._receive(10, 10.0)
        await self._ship(4)
        await self._landed_cost(receipt, 50.0)

        # 6 of 10 still here: 30 of the 50 is capitalized, 20 is cost of goods already gone.
        self.assertEqual(await self._sub(), (90.0, 6.0))
        self.assertEqual(await self._gl(self.valuation), 90.0)
        self.assertEqual(await self._gl(self.cogs), 60.0)

        await self._ship(6)
        self.assertEqual(await self._sub(), (0.0, 0.0))
        self.assertEqual(await self._gl(self.valuation), 0.0)
        self.assertEqual(await self._gl(self.cogs), 150.0)

    async def test_standard_landed_cost_is_a_purchase_price_variance(self):
        await self._variant("Standard")
        receipt = await self._receive(10, 8.0)  # valued at standard 10
        lc = await self._landed_cost(receipt, 50.0)

        # The goods stay at their standard; the charge is what buying them cost beyond it.
        self.assertEqual(await self._sub(), (100.0, 10.0))
        self.assertEqual(await self._open_value(), 100.0)
        self.assertEqual(await self._gl(self.valuation), 100.0)
        self.assertEqual(await self._gl(self.ppv), 50.0)
        self.assertEqual(await self._gl(self.freight), -50.0)
        await lc.fetch_related("allocations", "cost_layers")
        self.assertTrue(all(a.booked_as_variance for a in lc.allocations))
        self.assertEqual(list(lc.cost_layers or []), [])

        # Shipped at standard — nothing of the charge is left to strand.
        await self._ship(10)
        self.assertEqual(await self._sub(), (0.0, 0.0))
        self.assertEqual(await self._gl(self.valuation), 0.0)
        self.assertEqual(await self._gl(self.cogs), 100.0)

    async def test_cancel_takes_a_standard_variance_back_out(self):
        await self._variant("Standard")
        receipt = await self._receive(10, 8.0)
        lc = await self._landed_cost(receipt, 50.0)
        await self._ship(4)
        await lc.action_cancel()
        self.assertEqual(await self._sub(), (60.0, 6.0))
        self.assertEqual(await self._gl(self.valuation), 60.0)
        self.assertEqual(await self._gl(self.ppv), 0.0)
        self.assertEqual(await self._gl(self.freight), 0.0)
        self.assertEqual(await self._gl(self.cogs), 40.0)

    async def test_standard_without_a_standard_absorbs_the_landed_cost(self):
        # No standard set: held at a standard of nothing the goods would come in free, so
        # they are carried at what they cost — the receipt's price and the charge on it.
        await self._variant("Standard", cost=0.0)
        receipt = await self._receive(10, 8.0)
        self.assertEqual(await self._sub(), (80.0, 10.0))
        await self._landed_cost(receipt, 20.0)
        self.assertEqual(await self._sub(), (100.0, 10.0))
        self.assertEqual(await self._gl(self.valuation), 100.0)
        self.assertEqual(await self._gl(self.ppv), 0.0)

        await self._ship(10)
        self.assertEqual(await self._sub(), (0.0, 0.0))
        self.assertEqual(await self._gl(self.cogs), 100.0)

    async def test_mixed_receipt_splits_per_line(self):
        # One receipt, one charge: the FIFO goods take their share into stock, the standard
        # goods' share is a variance. Split by value: 100 each, so 25 each.
        fifo = await self._variant("FIFO", name="Mixed FIFO")
        standard = await self._variant("Standard", name="Mixed Standard")
        receipt = await self._receive(10, 10.0, variant=fifo)
        await self._receive(10, 7.0, variant=standard, transfer=receipt)  # at standard 10
        lc = await self._landed_cost(receipt, 50.0)

        self.assertEqual(await self._sub(fifo), (125.0, 10.0))
        self.assertEqual(await self._sub(standard), (100.0, 10.0))
        self.assertEqual(await self._open_value(standard), 100.0)
        self.assertEqual(await self._gl(self.ppv), 25.0)
        self.assertEqual(await self._gl(self.freight), -50.0)
        # Stock accounts = layers.
        self.assertEqual(
            await self._gl(self.valuation),
            round((await self._sub(fifo))[0] + (await self._sub(standard))[0], 2),
        )
        await lc.fetch_related("allocations", "allocations__product_variant")
        flags = {a.product_variant.id: a.booked_as_variance for a in lc.allocations}
        self.assertEqual(flags, {fifo.id: False, standard.id: True})

        await lc.action_cancel()
        self.assertEqual(await self._sub(fifo), (100.0, 10.0))
        self.assertEqual(await self._sub(standard), (100.0, 10.0))
        self.assertEqual(await self._gl(self.ppv), 0.0)
        self.assertEqual(await self._gl(self.valuation), 200.0)

    async def test_cancel_takes_the_cost_back_out(self):
        await self._variant("FIFO")
        receipt = await self._receive(10, 10.0)
        lc = await self._landed_cost(receipt, 50.0)
        await self._ship(4)  # carries 20 of the landed cost out with it
        await lc.action_cancel()
        self.assertEqual(await self._sub(), (60.0, 6.0))
        self.assertEqual(await self._gl(self.valuation), 60.0)
        self.assertEqual(await self._gl(self.freight), 0.0)
        self.assertEqual(await self._gl(self.cogs), 40.0)

    async def test_foreign_currency_landed_cost_is_translated_in_both_ledgers(self):
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")
        await self._variant("Average")
        receipt = await self._receive(10, 10.0)
        with elevate():
            foreign = await Currency.filter(name__neq=self.currency.name).include_archived().first()
            if not foreign.active:
                await foreign.update(active=True)
            await CurrencyRate.create(currency=foreign.id, company=self.company.id, rate=0.5, date=date.today())
        expected = round(
            await CurrencyRate.convert(50.0, foreign.id, self.currency.id, self.company.id, date.today()), 2
        )
        self.assertNotEqual(expected, 50.0)

        await self._landed_cost(receipt, 50.0, currency=foreign)

        self.assertEqual(await self._gl(self.valuation), round(100.0 + expected, 2))
        self.assertEqual(await self._sub(), (round(100.0 + expected, 2), 10.0))


class TestLandedCostIsDatedOnTheCompanysDay(LandedCostValuationBase):
    """The capitalization entry carries the company's day, not the UTC date of its moment.

    The cost enters the goods at a moment (an instant), and the entry used to be dated with
    that instant's UTC date — for a few hours either side of midnight the neighbouring day,
    and at a month's end the neighbouring period. The company here is placed in whichever
    far zone has a different date from UTC right now, so the test cannot pass by the clock.
    """

    async def test_the_entry_is_dated_the_companys_day(self):
        from fullfinity.engine.base import as_company, company_today, utc_now

        zone = "Pacific/Kiritimati" if utc_now().hour >= 10 else "Pacific/Pago Pago"
        await self.company.update(timezone=zone)
        today = await company_today(self.company.id)
        self.assertNotEqual(today, utc_now().date())

        await self._variant("FIFO")
        transfer = await get_model("Transfer").create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier_loc, dest_location=self.stock_loc,
        )
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=5, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=10.0, transfer=transfer,
        )
        # Raised while acting for its own company, as a user in that company raises it.
        with as_company(self.company.id):
            lc = await self._landed_cost(transfer, 20.0)
        lc = await get_model("LandedCost").filter(id=lc.id).prefetch_related("journal_entry").first()
        self.assertEqual(lc.date, today)
        self.assertEqual(lc.journal_entry.date, today)
