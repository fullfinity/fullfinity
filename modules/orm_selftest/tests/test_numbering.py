# SPDX-License-Identifier: Apache-2.0
"""`_numbering` — a column the engine fills from the documents that already exist.

There is no counter to consult, so nothing can fall behind: the highest value already
carrying this period's prefix IS what has been used. That is the property worth pinning,
because the failure it replaces was permanent — a counter left behind by an import made
every subsequent document collide, and only an administrator editing the counter fixed it.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k numbering
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class NumberingTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Sequence = get_model("Sequence")
        cls.sequence = await Sequence.filter(
            identifier="orm_selftest_sequence"
        ).first()
        if not cls.sequence:
            cls.sequence = (await Sequence.create(
                identifier="orm_selftest_sequence",
                name="ORM Selftest Sequence",
                prefix="ZOO-",
                size=5,
            ))[0]

    def counter_of(self, value):
        return int(value.rsplit("-", 1)[-1])


class NumberedColumnTest(NumberingTestBase):
    """`when: "create"` — the column is filled as the row is written."""

    async def test_a_created_record_is_numbered(self):
        record = (await get_model("OrmNumbered").create(name="first"))[0]
        self.assertTrue(
            record.reference.startswith("ZOO-"),
            "the column was not filled from the declared sequence",
        )

    async def test_two_records_do_not_share_a_number(self):
        Numbered = get_model("OrmNumbered")
        a = (await Numbered.create(name="a"))[0]
        b = (await Numbered.create(name="b"))[0]
        self.assertNotEqual(a.reference, b.reference)
        self.assertEqual(
            self.counter_of(b.reference), self.counter_of(a.reference) + 1,
            "numbering did not continue from the record that already existed",
        )

    async def test_a_bulk_create_does_not_reuse_one_number(self):
        """Nothing in the batch is on disk yet, so the query alone cannot separate them."""
        rows = await get_model("OrmNumbered").create(
            [{"name": "x"}, {"name": "y"}, {"name": "z"}]
        )
        references = [r.reference for r in rows]
        self.assertEqual(
            len(set(references)), 3,
            f"a bulk create issued the same number more than once: {references}",
        )

    async def test_a_supplied_number_is_kept_and_moves_the_series_on(self):
        """The case a counter cannot survive: a row written with its own number."""
        Numbered = get_model("OrmNumbered")
        imported = (await Numbered.create(name="imported", reference="ZOO-00500"))[0]
        self.assertEqual(imported.reference, "ZOO-00500", "the supplied number was overwritten")

        nxt = (await Numbered.create(name="after"))[0]
        self.assertEqual(
            self.counter_of(nxt.reference), 501,
            "numbering ignored a record that arrived carrying its own number",
        )


class AssignNumberTest(NumberingTestBase):
    """`assign_number` — `when: "assign"`, for a column earned later than the row."""

    async def test_the_column_is_empty_until_it_is_asked_for(self):
        record = (await get_model("OrmNumbered").create(name="unposted"))[0]
        self.assertFalse(
            record.posted_reference,
            "an `assign` column must stay empty — a number spent on a record that is "
            "abandoned is a gap in the series",
        )

    async def test_assign_number_fills_the_column(self):
        record = (await get_model("OrmNumbered").create(name="to post"))[0]
        value = await record.assign_number("posted_reference")

        self.assertTrue(value.startswith("ZOO-"))
        reread = await get_model("OrmNumbered").filter(id=record.id).first()
        self.assertEqual(
            reread.posted_reference, value,
            "assign_number returned a number it did not persist",
        )

    async def test_assign_number_is_idempotent(self):
        """Re-posting a cancelled document keeps the number it was issued."""
        record = (await get_model("OrmNumbered").create(name="repost"))[0]
        first = await record.assign_number("posted_reference")
        second = await record.assign_number("posted_reference")

        self.assertEqual(
            first, second,
            "asking twice issued a second number and abandoned the first",
        )


class OneRunPerSeriesTest(NumberingTestBase):
    """A run is the SERIES, not the table — every column drawing on one shares its numbers.

    `reference` and `posted_reference` both number from `orm_selftest_sequence` in the
    same scope, so they are one run between them. Deriving from the caller's own column
    alone read half of it and handed back a number the other half already held. That is
    not a zoo curiosity: a journal's series is drawn on by the document, by the ledger
    entry posting writes (which carries the document's own number), and by a payment —
    and a register close taking one of those numbers wedged invoice posting for good.
    """

    async def test_a_number_a_peer_column_holds_is_not_offered_again(self):
        Numbered = get_model("OrmNumbered")
        record = (await Numbered.create(name="holds one"))[0]
        assigned = await record.assign_number("posted_reference")

        self.assertNotEqual(
            assigned, record.reference,
            "a column was handed the number its peer in the same series already holds",
        )
        self.assertEqual(
            self.counter_of(assigned), self.counter_of(record.reference) + 1,
            "numbering did not continue from the peer column that already spent a number",
        )

    async def test_the_run_continues_across_both_columns(self):
        Numbered = get_model("OrmNumbered")
        first = (await Numbered.create(name="first"))[0]              # spends one
        assigned = await first.assign_number("posted_reference")      # spends the next
        second = (await Numbered.create(name="second"))[0]            # must follow it

        issued = [first.reference, assigned, second.reference]
        self.assertEqual(
            len(set(issued)), 3, f"the run issued one number twice: {issued}",
        )
        self.assertEqual(
            self.counter_of(second.reference), self.counter_of(first.reference) + 2,
            "a created column ignored the number an assigned one had just taken",
        )


class NumberingFieldAccessorTest(NumberingTestBase):
    """`numbering_field` — reads a field off either shape a numbering override is handed.

    The override is called with the vals mapping at create and with the saved record at
    assign. An override that had to know which one it got would be written around that
    engine detail, so it does not have to.
    """

    async def test_it_reads_from_the_vals_mapping(self):
        Numbered = get_model("OrmNumbered")
        self.assertEqual(
            await Numbered.numbering_field({"name": "from vals"}, "name"), "from vals"
        )

    async def test_it_reads_from_a_saved_record(self):
        Numbered = get_model("OrmNumbered")
        record = (await Numbered.create(name="from record"))[0]
        self.assertEqual(
            await Numbered.numbering_field(record, "name"), "from record"
        )

    async def test_an_absent_field_gives_the_default(self):
        Numbered = get_model("OrmNumbered")
        self.assertIsNone(await Numbered.numbering_field({}, "name"))
        self.assertEqual(
            await Numbered.numbering_field({}, "name", "fallback"), "fallback"
        )
        self.assertEqual(
            await Numbered.numbering_field(None, "name", "fallback"), "fallback",
            "no record at all must give the default rather than raise",
        )


class DuplicateIsRenumberedTest(NumberingTestBase):
    """Duplicate never copies a numbered column — fullfinity/fullfinity#53.

    The copy is a new record, so it is numbered like one. Copied, its reference collided with
    the original's on the unique constraint (Duplicate failed), or — with no constraint —
    two records silently answered to one number. Nothing on the column has to say so.
    """

    async def test_a_create_numbered_column_is_numbered_afresh(self):
        original = (await get_model("OrmNumbered").create(name="original"))[0]
        copy = await original.clone()
        self.assertNotEqual(copy.reference, original.reference,
                            "the copy kept its original's reference")
        self.assertEqual(self.counter_of(copy.reference), self.counter_of(original.reference) + 1,
                         "the copy was not numbered from the series")

    async def test_an_assigned_number_is_left_for_the_copy_to_earn(self):
        original = (await get_model("OrmNumbered").create(name="posted"))[0]
        await original.assign_number("posted_reference")
        copy = await original.clone()
        self.assertFalse(copy.posted_reference,
                         "a number earned at posting was carried onto an unposted copy")


class DuplicateResetsWorkflowStatusTest(TestCase):
    """Duplicate starts the copy at its workflow status's default — fullfinity/fullfinity#53.

    Copied, a posted entry's duplicate was born Posted without ever being posted, and a frozen
    record's copy was frozen before anyone had edited it.
    """

    async def test_a_final_record_is_copied_as_a_new_one(self):
        note = (await get_model("OrmLockedNote").create(name="locked", state="Locked"))[0]
        copy = await note.clone()
        self.assertEqual(copy.state, "Open")
        self.assertEqual(copy.name, "locked", "the rest of the record was not copied")
