# SPDX-License-Identifier: Apache-2.0
"""A record's company-scoped field answers for the company IN FORCE, not the one it was
loaded under.

A `company_scoped` field is a function of the record and the company. The page holds the
whole stored per-company map, and every read resolved it for the company that was in force
when the page was BUILT — so a record loaded while acting for A, handed to code running
inside `as_company(B)`, answered with A's value. No error: just A's stock account on B's
posting, A's cost in B's valuation. Reads now resolve at READ time, which needs no query
(the map is on the page), so the wrong read cannot happen. A slot built from a value that
was already resolved for one company — which does not know the others — refuses to answer
for another company instead of guessing.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k company_scoped_reads
"""

import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.testing import TestCase


class CompanyScopedReadsFollowTheCompanyInForce(TestCase):
    async def setUp(self):
        sfx = uuid.uuid4().hex[:6]
        Company = get_model("Company")
        currency = await get_model("Currency").filter(name="USD").first()
        self.a = (await Company.create(name=f"CSR A {sfx}", currency=currency.id))[0].id
        self.b = (await Company.create(name=f"CSR B {sfx}", currency=currency.id))[0].id
        Flags = get_model("OrmFlags")
        self.record_id = (await Flags.create(name=f"CSR {sfx}"))[0].id
        for company, note in ((self.a, "for A"), (self.b, "for B")):
            with as_company(company):
                record = await Flags.filter(id=self.record_id).first()
                await record.update(per_company_note=note)

    async def _load(self, company):
        with as_company(company):
            return await get_model("OrmFlags").filter(id=self.record_id).first()

    async def test_a_record_loaded_for_one_company_answers_for_the_one_in_force(self):
        record = await self._load(self.a)
        with as_company(self.a):
            self.assertEqual(record.per_company_note, "for A")
        with as_company(self.b):
            self.assertEqual(
                record.per_company_note, "for B",
                "a record loaded for A must answer B's value while B is in force",
            )
            self.assertEqual(record._data["per_company_note"], "for B")

    async def test_a_company_with_no_value_reads_the_shared_one_not_the_loaders(self):
        c = (await get_model("Company").create(name=f"CSR C {uuid.uuid4().hex[:6]}"))[0].id
        record = await self._load(self.a)
        with as_company(c):
            self.assertFalse(
                record.per_company_note,
                "C never set a value, so it reads the shared one (none) — never A's",
            )

    async def test_an_assignment_lands_under_the_company_in_force(self):
        record = await self._load(self.a)
        with as_company(self.b):
            await record.update(per_company_note="B again")
            self.assertEqual(record.per_company_note, "B again")
        with as_company(self.a):
            self.assertEqual(record.per_company_note, "for A")
            self.assertEqual((await self._load(self.a)).per_company_note, "for A")
        with as_company(self.b):
            self.assertEqual((await self._load(self.b)).per_company_note, "B again")

    async def test_serialize_answers_for_the_company_in_force(self):
        from fullfinity.engine.utils import serialize

        record = await self._load(self.a)
        with as_company(self.b):
            payload = await serialize(record, ["per_company_note"])
        self.assertEqual(payload["per_company_note"], "for B")

    async def test_a_slot_built_from_a_resolved_value_refuses_another_company(self):
        """A page built from an already-resolved value (a payload, a `.values()` row) knows
        that one company's answer and nothing else. Asked for another it raises, naming the
        field and both companies — the shared fallback would be a guess."""
        from fullfinity.engine.columnar import ColumnarRecordset

        Flags = get_model("OrmFlags")
        with as_company(self.a):
            page = ColumnarRecordset.from_rows(
                [{"id": self.record_id, "per_company_note": "resolved for A"}], Flags
            )
            row = list(page)[0]
            self.assertEqual(row.per_company_note, "resolved for A")
        with as_company(self.b):
            with self.assertRaises(ORMError) as caught:
                row.per_company_note
        message = str(caught.exception)
        self.assertIn("per_company_note", message)
        self.assertIn(f"company {self.a}", message)
        self.assertIn(f"company {self.b}", message)

    async def test_a_value_calculated_from_a_scoped_one_refuses_another_company(self):
        """A non-stored compute over a company-scoped field is calculated once, for the
        company in force at load, and cannot recompute on a plain read — so reading it while
        another company is in force raises instead of answering the first company's value."""
        record = await self._load(self.a)
        with as_company(self.a):
            self.assertEqual(record.per_company_shout, "FOR A")
        with as_company(self.b):
            with self.assertRaises(ORMError) as caught:
                record.per_company_shout
            self.assertIn("per_company_shout", str(caught.exception))
            self.assertEqual((await self._load(self.b)).per_company_shout, "FOR B")


class CompanyScopedDefaults(TestCase):
    """A company with no value stored reads the field's declared default — on the record and
    in SQL alike. Every record that existed before a company-scoped field was added holds an
    empty map, and these read as nothing: the AI provider (default Anthropic) read empty and
    AI switched itself off."""

    async def setUp(self):
        sfx = uuid.uuid4().hex[:6]
        currency = await get_model("Currency").filter(name="USD").first()
        self.company = (await get_model("Company").create(name=f"CSD {sfx}", currency=currency.id))[0].id
        Flags = get_model("OrmFlags")
        self.record_id = (await Flags.create(name=f"CSD {sfx}"))[0].id
        await Flags.flush("OrmFlags")
        # As a record that predates the fields: nothing stored for any company.
        await self.env.conn.execute(
            f'UPDATE "{Flags._table_name}" SET per_company_level = \'{{}}\', '
            f"per_company_mode = '{{}}', per_company_note = '{{}}' WHERE id = $1",
            self.record_id,
        )

    async def _read(self):
        with as_company(self.company):
            return await get_model("OrmFlags").filter(id=self.record_id).first()

    async def test_a_company_with_nothing_stored_reads_the_declared_default(self):
        record = await self._read()
        with as_company(self.company):
            self.assertEqual(record.per_company_mode, "Standard")
            self.assertEqual(record.per_company_level, 0)

    async def test_a_filter_agrees_with_the_read(self):
        Flags = get_model("OrmFlags")
        with as_company(self.company):
            self.assertTrue(await Flags.filter(id=self.record_id, per_company_mode="Standard").first())
            self.assertTrue(await Flags.filter(id=self.record_id, per_company_level=0).first())
            self.assertFalse(await Flags.filter(id=self.record_id, per_company_mode="Express").first())

    async def test_a_field_without_a_default_still_reads_nothing(self):
        record = await self._read()
        with as_company(self.company):
            self.assertFalse(record.per_company_note)
            self.assertTrue(await get_model("OrmFlags").filter(id=self.record_id, per_company_note__isnull=True).first())

    async def test_a_stored_value_wins_over_the_default(self):
        with as_company(self.company):
            record = await get_model("OrmFlags").filter(id=self.record_id).first()
            await record.update(per_company_mode="Express")
        record = await self._read()
        with as_company(self.company):
            self.assertEqual(record.per_company_mode, "Express")
            self.assertTrue(await get_model("OrmFlags").filter(id=self.record_id, per_company_mode="Express").first())
