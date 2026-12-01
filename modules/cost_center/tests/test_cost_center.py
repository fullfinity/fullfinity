# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ValidationError


class DimensionTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"CC Co {sfx}", currency=cls.usd.id)
        cls.expense = await Account.create(name="Rent", code=f"6-{sfx}", type="Expense")
        cls.bank = await Account.create(name="Bank", code=f"1-{sfx}", type="Bank and Cash")

        seq = await Sequence.create(identifier=f"cc_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

    async def _dimension(self, name):
        return await get_model("Dimension").create(name=name, company=self.company.id)

    async def _tag(self, name, dimension):
        return await get_model("DimensionValue").create(
            name=name, code=f"T-{uuid.uuid4().hex[:5]}", dimension=dimension.id,
            company=self.company, currency=self.usd,
        )

    async def _post(self, lines):
        """lines: list of (account, debit, credit, [(tag, percent), ...] | None)."""
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Distribution = get_model("DimensionSplit")
        entry = await JournalEntry.create(
            date=date(2026, 1, 1), journal=self.journal.id, currency=self.usd.id, state="Draft"
        )
        for account, debit, credit, dist in lines:
            jel = await JournalEntryLine.create(
                entry=entry, account=account, debit=debit, credit=credit, label="Test"
            )
            for tag, pct in dist or []:
                await Distribution.create(journal_entry_line=jel.id, dimension_value=tag.id, percent=pct)
        await entry.post()
        return entry


class TestRowPanelSaveShape(DimensionTestBase):
    """The payload a row PANEL produces must survive a save at depth.

    A `detail: true` field renders inside the grid that owns the row, so its edits leave in
    that row's own commands: the document writes `lines: [["edit", id, {dimension_splits:
    [...]}]]`. That is a command list nested inside an EDIT — one level deeper than the create
    path any existing test covers, and the level the dimension split actually uses,
    since a journal line is edited far more often than it is created.

    Written against the ORM rather than the renderer on purpose: this pins the CONTRACT the
    panel depends on, so a change to relational writes fails here instead of silently dropping
    a user's distribution on save.
    """

    async def test_nested_commands_on_an_edited_row(self):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Distribution = get_model("DimensionSplit")

        dim = await self._dimension("Cost Centre")
        north = await self._tag("North", dim)
        south = await self._tag("South", dim)

        entry = await JournalEntry.create(
            date=date(2026, 1, 1), journal=self.journal.id, currency=self.usd.id, state="Draft"
        )
        line = await JournalEntryLine.create(
            entry=entry, account=self.expense, debit=100.0, credit=0.0, label="Rent"
        )
        # An entry has to balance before it will accept a write, so it gets its other side.
        await JournalEntryLine.create(
            entry=entry, account=self.bank, debit=0.0, credit=100.0, label="Rent"
        )

        # CREATE through an edited row — the panel's first save on an existing line.
        await entry.update(
            lines=[["edit", line[0].id, {"dimension_splits": [["create", {"dimension_value": north.id, "percent": 60.0}]]}]]
        )
        rows = await Distribution.filter(journal_entry_line=line[0].id).all()
        self.assertEqual(len(rows), 1, "the panel's row must survive a save nested in an edit")
        self.assertEqual(rows[0].percent, 60.0)

        # EDIT through an edited row — changing what the panel already holds.
        await entry.update(
            lines=[["edit", line[0].id, {"dimension_splits": [["edit", rows[0].id, {"percent": 75.0}]]}]]
        )
        rows = await Distribution.filter(journal_entry_line=line[0].id).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].percent, 75.0, "an edit at depth must reach the grandchild")

        # ADD a second, then DELETE the first — the other two commands the grid emits.
        await entry.update(
            lines=[["edit", line[0].id, {"dimension_splits": [["create", {"dimension_value": south.id, "percent": 25.0}]]}]]
        )
        rows = await Distribution.filter(journal_entry_line=line[0].id).order_by("id ASC").all()
        self.assertEqual(len(rows), 2)

        await entry.update(
            lines=[["edit", line[0].id, {"dimension_splits": [["delete", [rows[0].id]]]}]]
        )
        remaining = await Distribution.filter(journal_entry_line=line[0].id).all()
        self.assertEqual(len(remaining), 1, "a delete at depth must reach the grandchild too")
        self.assertEqual(remaining[0].dimension_value_id, south.id)

        # The line itself is untouched by any of it — a panel save edits the fields it drew,
        # never the row wholesale. (A partial payload that REPLACED the row is exactly how a
        # drawer-style save wiped one.)
        fresh = await JournalEntryLine.filter(id=line[0].id).get()
        self.assertEqual(fresh.debit, 100.0)
        self.assertEqual(fresh.label, "Rent")


class TestValueBalance(DimensionTestBase):
    async def test_full_distribution_is_query_derived(self):
        dim = await self._dimension("Departments")
        eng = await self._tag("Engineering", dim)
        await self._post([
            (self.expense, 100.0, 0.0, [(eng, 100.0)]),  # cost 100, 100% to Engineering
            (self.bank, 0.0, 100.0, None),
        ])
        DimensionValue = get_model("DimensionValue")
        self.assertAlmostEqual(await DimensionValue.balance_between(eng.id), -100.0, places=2)  # debit → cost

    async def test_percentage_split_within_dimension(self):
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        ops = await self._tag("Ops", dim)
        await self._post([
            (self.expense, 100.0, 0.0, [(eng, 60.0), (ops, 40.0)]),
            (self.bank, 0.0, 100.0, None),
        ])
        DimensionValue = get_model("DimensionValue")
        self.assertAlmostEqual(await DimensionValue.balance_between(eng.id), -60.0, places=2)
        self.assertAlmostEqual(await DimensionValue.balance_between(ops.id), -40.0, places=2)

    async def test_multi_axis_same_line(self):
        dept = await self._dimension("Dept")
        proj = await self._dimension("Proj")
        eng = await self._tag("Eng", dept)
        apex = await self._tag("Apex", proj)
        # One line distributed 100% on Dept AND 100% on Proj — different axes, both count fully.
        await self._post([
            (self.expense, 100.0, 0.0, [(eng, 100.0), (apex, 100.0)]),
            (self.bank, 0.0, 100.0, None),
        ])
        DimensionValue = get_model("DimensionValue")
        self.assertAlmostEqual(await DimensionValue.balance_between(eng.id), -100.0, places=2)
        self.assertAlmostEqual(await DimensionValue.balance_between(apex.id), -100.0, places=2)

    async def test_revenue_is_positive(self):
        dim = await self._dimension("Departments")
        sales = await self._tag("Sales", dim)
        await self._post([
            (self.bank, 200.0, 0.0, None),
            (self.expense, 0.0, 200.0, [(sales, 100.0)]),  # credit on tagged line → revenue
        ])
        DimensionValue = get_model("DimensionValue")
        self.assertAlmostEqual(await DimensionValue.balance_between(sales.id), 200.0, places=2)

    async def test_draft_entry_not_counted(self):
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Distribution = get_model("DimensionSplit")
        entry = await JournalEntry.create(date=date(2026, 1, 1), journal=self.journal.id, currency=self.usd.id, state="Draft")
        jel = await JournalEntryLine.create(entry=entry, account=self.expense, debit=100.0, credit=0.0, label="X")
        await Distribution.create(journal_entry_line=jel.id, dimension_value=eng.id, percent=100.0)
        # Never posted → excluded from the balance.
        DimensionValue = get_model("DimensionValue")
        self.assertAlmostEqual(await DimensionValue.balance_between(eng.id), 0.0, places=2)


class TestSplitValidation(DimensionTestBase):
    async def test_over_allocation_within_dimension_rejected(self):
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        ops = await self._tag("Ops", dim)
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Distribution = get_model("DimensionSplit")
        entry = await JournalEntry.create(date=date(2026, 1, 1), journal=self.journal.id, currency=self.usd.id, state="Draft")
        jel = await JournalEntryLine.create(entry=entry, account=self.expense, debit=100.0, credit=0.0, label="X")
        await Distribution.create(journal_entry_line=jel.id, dimension_value=eng.id, percent=70.0)
        with self.assertRaises(ValidationError):
            await Distribution.create(journal_entry_line=jel.id, dimension_value=ops.id, percent=40.0)  # 70+40 > 100

    async def test_percent_out_of_range_rejected(self):
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Distribution = get_model("DimensionSplit")
        entry = await JournalEntry.create(date=date(2026, 1, 1), journal=self.journal.id, currency=self.usd.id, state="Draft")
        jel = await JournalEntryLine.create(entry=entry, account=self.expense, debit=100.0, credit=0.0, label="X")
        with self.assertRaises(ValidationError):
            await Distribution.create(journal_entry_line=jel.id, dimension_value=eng.id, percent=150.0)


class TestDimensionReporting(DimensionTestBase):
    """The stored reporting projection (amount/date/posted/dimension) that the dimension
    Pivot aggregates in SQL. Its money math shares one helper with balance_between, so
    these tests exist mainly to prove the two can never disagree."""

    async def _slices(self, tag):
        return await get_model("DimensionSplit").filter(dimension_value=tag.id).all()

    async def test_stored_amount_matches_derived_balance(self):
        # THE invariant: what the report sums must equal what the tag reports as its balance.
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        ops = await self._tag("Ops", dim)
        await self._post([
            (self.expense, 250.0, 0.0, [(eng, 60.0), (ops, 40.0)]),
            (self.bank, 0.0, 250.0, None),
        ])
        DimensionValue = get_model("DimensionValue")
        for tag in (eng, ops):
            reported = sum((s.amount or 0) for s in await self._slices(tag) if s.posted)
            self.assertAlmostEqual(reported, await DimensionValue.balance_between(tag.id), places=2)

    async def test_amount_is_signed_by_direction(self):
        dim = await self._dimension("Departments")
        cost = await self._tag("Cost", dim)
        revenue = await self._tag("Revenue", dim)
        await self._post([
            (self.expense, 100.0, 0.0, [(cost, 100.0)]),      # debit  → negative
            (self.bank, 0.0, 100.0, [(revenue, 100.0)]),      # credit → positive
        ])
        self.assertAlmostEqual((await self._slices(cost))[0].amount, -100.0, places=2)
        self.assertAlmostEqual((await self._slices(revenue))[0].amount, 100.0, places=2)

    async def test_percent_scales_the_amount(self):
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        await self._post([
            (self.expense, 200.0, 0.0, [(eng, 25.0)]),
            (self.bank, 0.0, 200.0, None),
        ])
        self.assertAlmostEqual((await self._slices(eng))[0].amount, -50.0, places=2)  # 25% of 200

    async def test_dimension_mirrors_the_tag(self):
        # `dimension` is a related_field column so the pivot can GROUP BY axis in SQL.
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        await self._post([
            (self.expense, 100.0, 0.0, [(eng, 100.0)]),
            (self.bank, 0.0, 100.0, None),
        ])
        self.assertEqual((await self._slices(eng))[0].dimension_id, dim.id)

    async def test_posted_and_date_flattened_from_parent(self):
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        await self._post([
            (self.expense, 100.0, 0.0, [(eng, 100.0)]),
            (self.bank, 0.0, 100.0, None),
        ])
        slice_ = (await self._slices(eng))[0]
        self.assertTrue(slice_.posted)  # recomputed when the entry was posted
        self.assertEqual(slice_.date, date(2026, 1, 1))

    async def test_draft_slice_is_not_posted(self):
        # The report's global_filter is Q(posted=True), so a draft must not leak into it.
        dim = await self._dimension("Departments")
        eng = await self._tag("Eng", dim)
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Distribution = get_model("DimensionSplit")
        entry = await JournalEntry.create(
            date=date(2026, 1, 1), journal=self.journal.id, currency=self.usd.id, state="Draft"
        )
        jel = await JournalEntryLine.create(entry=entry, account=self.expense, debit=100.0, credit=0.0, label="X")
        await Distribution.create(journal_entry_line=jel.id, dimension_value=eng.id, percent=100.0)
        self.assertFalse((await self._slices(eng))[0].posted)


class TestDimensionWiring(DimensionTestBase):
    async def test_module_and_distribution_fields_present(self):
        Module = get_model("Module")
        self.assertIsNotNone(await Module.filter(identifier="cost_center").first())
        self.assertIn("dimension_splits", get_model("JournalEntryLine")._fields)
        self.assertIn("dimension_splits", get_model("FinancialDocumentLine")._fields)



from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase  # noqa: E402


class TestGeneratedLinesCarryNoSplit(InvoicingGapsTestBase):
    """A posted invoice's split counts through its document line; the journal lines posting
    generated must not carry one too, or the same amount counts twice."""

    async def test_a_split_on_an_invoices_journal_line_is_refused(self):
        invoice = await self._create_posted_invoice(amount=100.0)
        jel = await get_model("JournalEntryLine").filter(entry=invoice.entry_id).first()
        dimension = await get_model("Dimension").create(name=f"Dept {uuid.uuid4().hex[:5]}")
        value = await get_model("DimensionValue").create(name="Sales", dimension=dimension.id)
        with self.assertRaises(ValidationError):
            await get_model("DimensionSplit").create(journal_entry_line=jel.id, dimension_value=value.id)
