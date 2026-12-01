# SPDX-License-Identifier: Apache-2.0
"""Every scalar type stores what it was given and reads back the same fact.

Round-tripped through the DATABASE, not through the record in hand: the record can agree
with a value it never wrote. Each assertion names the value it expects, so a type whose
converter mangles something fails on that type rather than somewhere downstream.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k scalars
"""

from datetime import date, datetime

from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.engine.testing import TestCase


class _Base(TestCase):
    async def _reload(self, model_name, record_id):
        """The record as a fresh read gives it, with any buffered write landed first."""
        model = get_model(model_name)
        await model.flush()
        return await model.filter(id=record_id).first()


class ScalarRoundTripTest(_Base):
    """One assertion per type. A converter that mangles a value fails on its own name."""

    async def _make(self, **vals):
        vals.setdefault("name", "Scalar")
        return (await get_model("OrmScalar").create(**vals))[0]

    async def test_text_types_round_trip(self):
        record = await self._make(name="Widget", note="a longer body of text")
        fresh = await self._reload("OrmScalar", record.id)
        self.assertEqual(fresh.name, "Widget")
        self.assertEqual(fresh.note, "a longer body of text")

    async def test_numeric_types_round_trip(self):
        record = await self._make(count=42, big_count=9_000_000_000, ratio=1.5)
        fresh = await self._reload("OrmScalar", record.id)
        self.assertEqual(fresh.count, 42)
        self.assertEqual(
            fresh.big_count,
            9_000_000_000,
            "a BigInt must hold a value beyond a 32-bit Integer's range",
        )
        self.assertEqual(fresh.ratio, 1.5)

    async def test_boolean_round_trips_both_states(self):
        record = await self._make(enabled=True)
        self.assertTrue((await self._reload("OrmScalar", record.id)).enabled)
        await record.update(enabled=False)
        self.assertFalse((await self._reload("OrmScalar", record.id)).enabled)

    async def test_date_and_datetime_round_trip_as_python_objects(self):
        """A JSON payload posts these as ISO strings; what comes back must be a date."""
        record = await self._make(
            start_date=date(2026, 3, 4), start_time=datetime(2026, 3, 4, 5, 6, 7)
        )
        fresh = await self._reload("OrmScalar", record.id)
        self.assertEqual(fresh.start_date, date(2026, 3, 4))
        self.assertEqual(fresh.start_time.replace(microsecond=0), datetime(2026, 3, 4, 5, 6, 7))
        self.assertIsInstance(fresh.start_date, date)

    async def test_a_date_given_as_an_iso_string_is_parsed(self):
        """The shape every form and API payload actually sends."""
        record = await self._make(start_date="2026-07-08")
        fresh = await self._reload("OrmScalar", record.id)
        self.assertEqual(fresh.start_date, date(2026, 7, 8))

    async def test_selection_round_trips_the_readable_value(self):
        record = await self._make(state="Confirmed")
        self.assertEqual((await self._reload("OrmScalar", record.id)).state, "Confirmed")

    async def test_selection_refuses_a_value_outside_its_choices(self):
        with self.assertRaises(FullfinityError):
            await self._make(state="Nonexistent")

    async def test_json_round_trips_structure_not_a_string(self):
        payload = {"nested": {"list": [1, 2, 3]}, "flag": True}
        record = await self._make(payload=payload)
        fresh = await self._reload("OrmScalar", record.id)
        self.assertEqual(fresh.payload, payload)
        self.assertEqual(fresh.payload["nested"]["list"], [1, 2, 3])

    async def test_monetary_round_trips(self):
        record = await self._make(price=19.99)
        self.assertEqual((await self._reload("OrmScalar", record.id)).price, 19.99)

    async def test_encrypted_reads_back_as_plaintext_and_is_not_stored_as_such(self):
        """The point of the type: usable in Python, unreadable in the column."""
        record = await self._make(secret="hunter2")
        fresh = await self._reload("OrmScalar", record.id)
        self.assertEqual(fresh.secret, "hunter2")

        raw = await self.env.conn.fetchval(
            f'SELECT secret FROM "{get_model("OrmScalar")._table_name}" WHERE id = $1',
            record.id,
        )
        self.assertNotEqual(
            raw, "hunter2", "an Encrypted field stored its value in the clear"
        )

    async def test_binary_round_trips_bytes(self):
        blob = bytes(range(256))
        record = await self._make(blob=blob)
        self.assertEqual((await self._reload("OrmScalar", record.id)).blob, blob)

    async def test_an_unset_char_reads_as_empty_not_none(self):
        """The convention the whole tree relies on — pinned so it cannot drift silently."""
        record = await self._make()
        self.assertEqual((await self._reload("OrmScalar", record.id)).note, "")


class ScalarFlagTest(_Base):
    """The flags, each asserted on both sides: the refusal AND the acceptance."""

    async def _flags(self, **vals):
        vals.setdefault("name", "Row")
        return (await get_model("OrmFlags").create(**vals))[0]

    async def test_required_refuses_a_missing_value(self):
        with self.assertRaises(FullfinityError):
            await get_model("OrmFlags").create(code="no-name")

    async def test_unique_accepts_the_first_and_refuses_the_second(self):
        """`unique` is enforced by the COLUMN, not by the ORM.

        So a direct call surfaces asyncpg's own error; the HTTP middleware is what turns it
        into a message a user can read. Asserted at the layer that actually makes the
        promise rather than at the one that happens to be convenient.
        """
        import asyncpg

        await self._flags(code="UNIQ-1")
        with self.assertRaises(asyncpg.exceptions.UniqueViolationError):
            await self._flags(code="UNIQ-1")

    async def test_unique_does_not_constrain_a_plain_field(self):
        await self._flags(optional_code="SAME")
        await self._flags(optional_code="SAME")

    async def test_defaults_apply_on_create_and_reach_the_row(self):
        record = await self._flags()
        fresh = await self._reload("OrmFlags", record.id)
        self.assertEqual(fresh.constant_default, "constant")
        self.assertEqual(fresh.number_default, 42)
        self.assertTrue(fresh.flag_default)
        self.assertEqual(fresh.choice_default, "Beta")

    async def test_a_callable_default_is_computed_per_record(self):
        first = await self._flags(name="Alpha")
        second = await self._flags(name="Omega")
        self.assertEqual(first.callable_default, "derived-Alpha")
        self.assertEqual(second.callable_default, "derived-Omega")

    async def test_an_explicit_value_beats_the_default(self):
        record = await self._flags(constant_default="mine", number_default=7)
        fresh = await self._reload("OrmFlags", record.id)
        self.assertEqual(fresh.constant_default, "mine")
        self.assertEqual(fresh.number_default, 7)

    async def test_a_non_stored_compute_has_no_column(self):
        exists = await self.env.conn.fetchval(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_name = $1 AND column_name = $2",
            get_model("OrmFlags")._table_name,
            "transient_label",
        )
        self.assertEqual(exists, 0)

    async def test_an_index_exists_for_an_indexed_field(self):
        indexed = await self.env.conn.fetchval(
            "SELECT COUNT(*) FROM pg_indexes WHERE tablename = $1 AND indexdef LIKE $2",
            get_model("OrmFlags")._table_name,
            "%indexed%",
        )
        self.assertGreater(
            indexed, 0, "index=True declared no index — the flag is doing nothing"
        )


class RequiredAsyncFieldTest(_Base):
    """Required-ness is about what the CALLER supplied, not about how far conversion got.

    A `File` converts asynchronously — it creates an attachment row — so a supplied file is
    not in the record's columns at validation time. Checking the columns alone reported it
    missing and refused the save, which is what a product image did.
    """

    async def test_a_supplied_file_satisfies_required(self):
        record = (await get_model("OrmRequiredFile").create(
            name="With a file",
            document="probe.txt;text/plain;base64,aGVsbG8=",
        ))[0]
        self.assertIsNotNone(record.id)

    async def test_an_omitted_file_is_still_refused(self):
        """The guard has to keep working — the fix must not turn required off."""
        with self.assertRaises(FullfinityError):
            await get_model("OrmRequiredFile").create(name="No file at all")
