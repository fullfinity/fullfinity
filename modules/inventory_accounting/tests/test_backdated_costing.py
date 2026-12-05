# SPDX-License-Identifier: Apache-2.0
"""Back-dated stock movements: valued in the order the goods really moved.

A movement's effective date is when it happened. Dated behind movements already recorded,
it re-costs them: FIFO consumes in date order, Average recomputes the running average from
the back date, and each correction is booked on the date of the move it corrects — the
subledger and the general ledger agreeing to the cent throughout.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory_accounting -k backdated
"""

from datetime import timedelta
from unittest import mock

from fullfinity.engine.base import UserError, as_company, get_model, utc_now

from fullfinity.modules.inventory_accounting.tests.test_valuation_integrity import ValuationAuditBase


class BackdatedBase(ValuationAuditBase):
    async def setUp(self):
        await super().setUp()
        self.now = utc_now()

    def _ago(self, days):
        return self.now - timedelta(days=days)

    async def _in(self, qty, cost, days_ago=None, dest=None, variant=None):
        return await get_model("TransferMove").record(
            product_variant=variant or self.variant, quantity=qty, source_location=self.supplier_loc,
            dest_location=dest or self.stock_loc, move_type="Receipt", unit_cost=cost,
            move_date=self._ago(days_ago) if days_ago is not None else None,
        )

    async def _out(self, qty, days_ago=None, source=None, **kwargs):
        return await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, source_location=source or self.stock_loc,
            dest_location=self.customer_loc, move_type="Delivery",
            move_date=self._ago(days_ago) if days_ago is not None else None, **kwargs,
        )

    async def _move_value(self, move):
        """What a move's live layers say it is worth (negative for an issue)."""
        rows = await get_model("CostLayer").filter(transfer_move=move.id).values_list("total_cost", flat=True).all()
        return round(sum(float(value or 0) for value in rows), 2)

    async def _corrections(self):
        JournalEntry = get_model("JournalEntry")
        return await JournalEntry.filter(
            journal=self.journal, reference__startswith="Re-costed",
        ).prefetch_related("lines", "lines__account").all()


class TestBackdatedFifo(BackdatedBase):
    async def test_backdated_receipt_behind_an_issue_recosts_it(self):
        """In: 10 @ 10 (day −10), 10 @ 20 (day −5). Out: 15 (day −2) = 10 @ 10 + 5 @ 20 = 200.
        Then 10 @ 5 received, dated day −7: in date order the issue takes 10 @ 10 + 5 @ 5
        = 125. The 75 difference comes off cost of sales, dated on the issue's own day."""
        await self._variant("FIFO", cost=10.0)
        await self._in(10, 10.0, days_ago=10)
        await self._in(10, 20.0, days_ago=5)
        issue = await self._out(15, days_ago=2)
        self.assertEqual(await self._move_value(issue), -200.0)
        self.assertEqual(await self._gl(self.cogs), 200.0)

        await self._in(10, 5.0, days_ago=7)

        self.assertEqual(await self._move_value(issue), -125.0)
        self.assertEqual(await self._sub(), (225.0, 15.0))
        self.assertEqual(await self._gl(self.valuation), 225.0)
        self.assertEqual(await self._gl(self.cogs), 125.0)

        corrections = await self._corrections()
        self.assertEqual(len(corrections), 1)
        self.assertEqual(corrections[0].date, self._ago(2).date())
        cogs_line = self._leg(corrections[0], self.cogs)
        self.assertAlmostEqual(cogs_line.credit, 75.0, places=2)

        # The issue's own record says what it is worth now; the layers it had are kept,
        # archived, and counted by nothing.
        issue = await get_model("TransferMove").filter(id=issue.id).first()
        self.assertAlmostEqual(issue.unit_cost, 125.0 / 15, places=3)
        archived = await get_model("CostLayer").filter(
            transfer_move=issue.id, active=False
        ).include_archived().count()
        self.assertGreater(archived, 0)

        # The stock left behind is the units really still on hand: 5 @ 5 and 10 @ 20.
        open_layers = await get_model("CostLayer").filter(
            product_variant=self.variant.id, remaining_qty__gt=0
        ).order_by("valuation_date ASC").all()
        self.assertEqual(
            [(layer.remaining_qty, round(layer.remaining_value, 2)) for layer in open_layers],
            [(5.0, 25.0), (10.0, 200.0)],
        )

    async def test_backdated_delivery_costs_from_layers_open_then(self):
        """5 @ 10 in (day −10), 10 @ 20 in (day −2). 8 out dated day −5, negative stock
        allowed: on day −5 only the 5 @ 10 were there, so 3 go out short — valued at the
        product cost, then trued up by the day −2 receipt exactly as negative stock always
        is: cost of sales 50 + 3 × 20 = 110, and 7 @ 20 left."""
        await self._variant("FIFO", cost=10.0, allow_negative_stock=True)
        await self._in(5, 10.0, days_ago=10)
        await self._in(10, 20.0, days_ago=2)
        await self._out(8, days_ago=5, allow_negative=True)

        self.assertEqual(await self._sub(), (140.0, 7.0))
        self.assertEqual(await self._gl(self.valuation), 140.0)
        self.assertEqual(await self._gl(self.cogs), 110.0)
        self.assertEqual(await self._onhand(), 7.0)

    async def test_backdated_issue_cannot_take_stock_that_had_not_arrived(self):
        """Without negative stock, an issue dated before the goods it takes is refused —
        today's rule for today's stock, applied at the back date."""
        await self._variant("FIFO", cost=10.0)
        await self._in(5, 10.0, days_ago=10)
        await self._in(10, 20.0, days_ago=2)
        with self.assertRaises(UserError):
            await self._out(8, days_ago=5)
        self.assertEqual(await self._onhand(), 15.0)

    async def test_relocated_goods_follow_the_recost(self):
        """10 @ 10 in (day −10) to stock; picked to output (day −3); shipped from output
        (day −2) at 100. A receipt of 10 @ 5 dated day −12 — older than the stock the pick
        took — is what it really took first, so the pick carries 50 to output and the
        shipment costs 50."""
        await self._variant("FIFO", cost=10.0)
        Location = get_model("Location")
        TransferMove = get_model("TransferMove")
        output = await Location.create(name="BD Output", location_type="Storage", warehouse=self.warehouse)
        await self._in(10, 10.0, days_ago=10)
        await TransferMove.record(
            product_variant=self.variant, quantity=10, source_location=self.stock_loc,
            dest_location=output, move_type="Internal", move_date=self._ago(3),
        )
        ship = await self._out(10, days_ago=2, source=output)
        self.assertEqual(await self._gl(self.cogs), 100.0)

        await self._in(10, 5.0, days_ago=12)

        self.assertEqual(await self._move_value(ship), -50.0)
        self.assertEqual(await self._gl(self.cogs), 50.0)
        self.assertEqual(await self._sub(), (100.0, 10.0))
        self.assertEqual(await self._gl(self.valuation), 100.0)

    async def test_receipt_dated_after_everything_recosts_nothing(self):
        await self._variant("FIFO", cost=10.0)
        await self._in(10, 10.0, days_ago=10)
        await self._out(5, days_ago=5)
        await self._in(10, 30.0, days_ago=1)
        self.assertEqual(await self._corrections(), [])
        self.assertEqual(
            await get_model("CostLayer").filter(active=False).include_archived().count(), 0
        )


class TestBackdatedAverage(BackdatedBase):
    async def test_backdated_receipt_recomputes_the_running_average(self):
        """10 @ 10 in (day −10); 5 out (day −3) at 10 = 50. A receipt of 10 @ 20 dated
        day −6 lifts the average on day −3 to (100 + 200) / 20 = 15: the issue cost 75."""
        await self._variant("Average", cost=10.0)
        await self._in(10, 10.0, days_ago=10)
        issue = await self._out(5, days_ago=3)
        self.assertEqual(await self._gl(self.cogs), 50.0)

        await self._in(10, 20.0, days_ago=6)

        self.assertEqual(await self._move_value(issue), -75.0)
        self.assertEqual(await self._sub(), (225.0, 15.0))
        self.assertEqual(await self._gl(self.valuation), 225.0)
        self.assertEqual(await self._gl(self.cogs), 75.0)
        with as_company(self.company.id):
            self.assertAlmostEqual(float(await self.variant.get_cost_price()), 15.0, places=2)

        # The rest leaves at what is left, to the cent.
        await self._out(15)
        self.assertEqual(await self._sub(), (0.0, 0.0))
        self.assertEqual(await self._gl(self.valuation), 0.0)
        self.assertEqual(await self._gl(self.cogs), 300.0)

    async def test_backdated_delivery_takes_the_average_of_its_own_day(self):
        """10 @ 10 (day −10), 10 @ 30 (day −2): the average is 20 today, but on day −5 it
        was 10 — so 5 out dated day −5 cost 50."""
        await self._variant("Average", cost=10.0)
        await self._in(10, 10.0, days_ago=10)
        await self._in(10, 30.0, days_ago=2)
        issue = await self._out(5, days_ago=5)

        self.assertEqual(await self._move_value(issue), -50.0)
        self.assertEqual(await self._gl(self.cogs), 50.0)
        self.assertEqual(await self._sub(), (350.0, 15.0))
        self.assertEqual(await self._gl(self.valuation), 350.0)


class TestBackdatedStandard(BackdatedBase):
    async def test_standard_only_moves_the_date(self):
        await self._variant("Standard", cost=10.0)
        await self._in(10, 12.0, days_ago=10)
        await self._out(5, days_ago=3)
        late = await self._in(10, 7.0, days_ago=6)
        self.assertEqual(await self._corrections(), [])
        layers = await get_model("CostLayer").filter(transfer_move=late.id).all()
        self.assertEqual({layer.valuation_date for layer in layers}, {self._ago(6)})
        self.assertEqual(await self._gl(self.cogs), 50.0)
        self.assertEqual(await self._sub(), (150.0, 15.0))


class TestBackdatedRefusals(BackdatedBase):
    async def test_future_date_is_refused(self):
        await self._variant("FIFO", cost=10.0)
        with self.assertRaises(UserError):
            await self._in(10, 10.0, days_ago=-1)

    async def test_locked_period_is_refused(self):
        """The accounting lock date closes stock movements too; the day after it is open."""
        await self._variant("FIFO", cost=10.0)
        JournalEntry = get_model("JournalEntry")
        lock = mock.AsyncMock(return_value=self._ago(4).date())
        with mock.patch.object(JournalEntry, "locked_through", lock):
            with self.assertRaises(UserError):
                await self._in(10, 10.0, days_ago=5)
            await self._in(10, 10.0, days_ago=3)
        lock.assert_awaited()
        self.assertEqual(await self._sub(), (100.0, 10.0))

    async def test_revaluation_after_the_back_date_is_refused(self):
        """A costing-method change revalued the stock on hand on its own day; a movement
        dated before it would change that stock, so it is refused."""
        await self._variant("FIFO", cost=10.0)
        await self._in(10, 10.0, days_ago=10)
        CostLayer = get_model("CostLayer")
        with as_company(self.company.id):
            await CostLayer.rebase_pool(self.variant, self.company, 12.0, self._ago(4), origin="Revalued")
        with self.assertRaises(UserError):
            await self._in(5, 10.0, days_ago=6)
        await self._in(5, 10.0, days_ago=2)


class TestBackdatedMultiCompany(BackdatedBase):
    async def test_another_companys_backdated_receipt_leaves_this_one_alone(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        CompanyConfig = get_model("CompanyConfig")
        await self._variant("Average", cost=10.0)
        company_b = await Company.create(name="Backdate B Co")
        await company_b.update(currency=self.currency.id)
        await CompanyConfig.set_value("perpetual_inventory", True, company_b.id)
        await CompanyConfig.set_value("inventory_journal", self.journal.id, company_b.id)
        for account in (self.valuation, self.grir, self.cogs, self.deferred, self.adjustment):
            await account.update(companies=[["link", company_b.id]])
        warehouse_b = await Warehouse.create(name="Backdate B WH", code="BDB", company=company_b)
        await warehouse_b.fetch_related("location_stock")

        await self._in(10, 10.0, days_ago=10)
        issue = await self._out(5, days_ago=3)
        await self._in(10, 40.0, days_ago=6, dest=warehouse_b.location_stock)

        self.assertEqual(await self._move_value(issue), -50.0)
        self.assertEqual(await self._sub(company=self.company), (50.0, 5.0))
        self.assertEqual(await self._sub(company=company_b), (400.0, 10.0))
        self.assertEqual(await self._corrections(), [])


class TestBackdatedReturns(BackdatedBase):
    async def _transfer(self, transfer_type, source, dest, qty, effective=None):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        transfer = await Transfer.create(
            transfer_type=transfer_type, warehouse=self.warehouse,
            source_location=source, dest_location=dest,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        return await self._finish(transfer, effective)

    async def _finish(self, transfer, effective=None):
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=transfer.id).all():
            await line.update(done_qty=line.planned_qty)
        transfer = await Transfer.filter(id=transfer.id).first()
        if effective is not None:
            await transfer.update(effective_date=effective)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        return await Transfer.filter(id=transfer.id).first()

    async def test_return_of_a_recosted_delivery_comes_back_at_its_new_cost(self):
        """The delivery is re-costed from 200 to 125 for 15 units; 5 sent back re-enter at
        125 / 15 each, so the cost of sales they unwind is the one now booked."""
        await self._variant("FIFO", cost=10.0)
        await self._in(10, 10.0, days_ago=10)
        await self._in(10, 20.0, days_ago=5)
        delivery = await self._transfer(
            self.delivery_type, self.stock_loc, self.customer_loc, 15, effective=self._ago(2)
        )
        self.assertEqual(delivery.effective_date, self._ago(2))
        await self._in(10, 5.0, days_ago=7)
        self.assertEqual(await self._gl(self.cogs), 125.0)

        returned = await delivery.create_return_transfer()
        TransferPlan = get_model("TransferPlan")
        for plan in await TransferPlan.filter(transfer=returned.id).all():
            await plan.update(quantity=5)
        returned = await get_model("Transfer").filter(id=returned.id).first()
        await returned.action_confirm()
        # A return cannot be dated before the goods went out.
        with self.assertRaises(UserError):
            await self._finish(returned, effective=self._ago(3))
        await self._finish(returned, effective=self._ago(1))

        self.assertAlmostEqual(await self._gl(self.cogs), round(125.0 - 5 * 125.0 / 15, 2), places=2)
        # 30 received, 15 out, 5 back: 225 on hand before the return, plus what it unwound.
        self.assertEqual(await self._sub(), (round(225.0 + 5 * 125.0 / 15, 2), 20.0))
        self.assertEqual(await self._gl(self.valuation), round(225.0 + 5 * 125.0 / 15, 2))
