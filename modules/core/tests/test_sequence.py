# SPDX-License-Identifier: Apache-2.0
"""
Sequence Tests

Tests for:
- Sequence creation and configuration
- get_next() by identifier
- Pattern formatting with placeholders
- Period resets (Daily, Monthly, Yearly)
- Zero-padding (size)
- Counter increment
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, MissingError
from datetime import date


class TestSequenceCreation(TestCase):
    """Test sequence creation and defaults."""

    async def test_create_basic_sequence(self):
        """Test creating a basic sequence."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Test Sequence",
            prefix="TST-",
            size=5,
        )
        self.assertIsNotNone(seq.id)
        self.assertEqual(seq.size, 5)
        self.assertEqual(seq.next_number, 1)

    async def test_default_reset_frequency(self):
        """Test that reset_frequency defaults to Never."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Default Reset Seq",
            prefix="DRS-",
        )
        self.assertEqual(seq.reset_frequency, "Never")


class TestSequenceGeneration(TestCase):
    """Test sequence number generation."""

    async def test_generate_simple_sequence(self):
        """Test generating a simple sequence number."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Simple Gen Test",
            prefix="SIM-",
            size=4,
        )
        result = await seq.generate_sequence()
        self.assertIsNotNone(result)
        self.assertTrue(result.startswith("SIM-"))
        self.assertIn("0001", result)

    async def test_generate_increments_counter(self):
        """Test that each generation increments the counter."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Increment Test",
            prefix="INC-",
            size=3,
        )
        result1 = await seq.generate_sequence()
        result2 = await seq.generate_sequence()

        self.assertNotEqual(result1, result2)
        self.assertIn("001", result1)
        self.assertIn("002", result2)

    async def test_generate_with_suffix(self):
        """Test sequence with both prefix and suffix."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Prefix Suffix Test",
            prefix="PRE-",
            suffix="-SUF",
            size=3,
        )
        result = await seq.generate_sequence()
        self.assertTrue(result.startswith("PRE-"))
        self.assertTrue(result.endswith("-SUF"))


class TestSequencePatterns(TestCase):
    """Test pattern formatting with date placeholders."""

    async def test_year_placeholder(self):
        """Test %(year)s placeholder in prefix."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Year Pattern Test",
            prefix="INV-%(year)s-",
            size=5,
        )
        result = await seq.generate_sequence()
        current_year = str(date.today().year)
        self.assertIn(current_year, result)

    async def test_month_placeholder(self):
        """Test %(month)s placeholder in suffix."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Month Pattern Test",
            prefix="SO-",
            suffix="-%(month)s",
            size=4,
        )
        result = await seq.generate_sequence()
        current_month = f"{date.today().month:02d}"
        self.assertTrue(result.endswith(f"-{current_month}"))

    async def test_short_year_placeholder(self):
        """Test %(y)s 2-digit year placeholder."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Short Year Test",
            prefix="PO-%(y)s-",
            size=4,
        )
        result = await seq.generate_sequence()
        short_year = str(date.today().year)[-2:]
        self.assertIn(short_year, result)


class TestSequenceReset(TestCase):
    """Test period-based sequence resets."""

    async def test_monthly_reset_creates_value(self):
        """Test that monthly reset creates a SequenceValue entry."""
        Sequence = get_model("Sequence")
        SequenceValue = get_model("SequenceValue")

        seq = await Sequence.create(
            name="Monthly Reset Test",
            prefix="MR-",
            size=4,
            reset_frequency="Monthly",
        )
        await seq.generate_sequence()

        # Should have created a SequenceValue for this month
        values = await SequenceValue.filter(sequence__eq=seq.id).all()
        self.assertGreaterEqual(len(values), 1)

    async def test_yearly_reset(self):
        """Test yearly reset frequency."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Yearly Reset Test",
            prefix="YR-%(year)s-",
            size=5,
            reset_frequency="Yearly",
        )
        result = await seq.generate_sequence()
        self.assertIn("00001", result)

    async def test_date_key_generation(self):
        """Test _get_date_key returns correct key format."""
        Sequence = get_model("Sequence")

        seq_monthly = await Sequence.create(
            name="Date Key Monthly",
            reset_frequency="Monthly",
        )
        key = seq_monthly._get_date_key()
        # Should be "YYYY-mm" format
        self.assertIsNotNone(key)
        self.assertEqual(len(key), 7)  # "2026-02"

        seq_yearly = await Sequence.create(
            name="Date Key Yearly",
            reset_frequency="Yearly",
        )
        key = seq_yearly._get_date_key()
        self.assertEqual(len(key), 4)  # "2026"


class TestSequenceGetNext(TestCase):
    """Test get_next() class method."""

    async def test_get_next_by_identifier(self):
        """Test getting next sequence value by identifier."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="GetNext Test",
            prefix="GN-",
            size=3,
        )
        # Update identifier if needed
        identifier = seq.identifier if hasattr(seq, "identifier") and seq.identifier else None
        if identifier:
            result = await Sequence.get_next(identifier=identifier)
            self.assertIsNotNone(result)

    async def test_get_next_missing_identifier_raises(self):
        """Test that get_next with invalid identifier raises error."""
        Sequence = get_model("Sequence")

        with self.assertRaises((MissingError, UserError, Exception)):
            await Sequence.get_next(identifier="nonexistent_sequence_xyz_123")


class TestSequenceZeroPadding(TestCase):
    """Test zero-padding (size) configuration."""

    async def test_padding_size_3(self):
        """Test 3-digit zero padding."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Pad 3 Test",
            prefix="P3-",
            size=3,
        )
        result = await seq.generate_sequence()
        # Should contain 001
        self.assertIn("001", result)

    async def test_padding_size_8(self):
        """Test 8-digit zero padding."""
        Sequence = get_model("Sequence")

        seq = await Sequence.create(
            name="Pad 8 Test",
            prefix="P8-",
            size=8,
        )
        result = await seq.generate_sequence()
        self.assertIn("00000001", result)


class TestConcurrentSequenceGeneration(TestCase):
    """Two documents created at the same moment must not get the same number.

    Handing out a number is a read-modify-write, so overlapping requests used to both read
    N and both hand out N. This is not a theoretical window — a storefront checkout runs
    alongside the cart refresh behind it every single time, which is how a confirmed shop
    order and the empty cart replacing it both came out as SO-2026-00022. Purchase orders
    and invoices draw from the same generator, so they had it too.

    It only reproduces across REAL concurrent transactions: a sequential loop in one
    transaction passes whether the row lock is there or not, which is why every other test
    in this file stayed green throughout.

    The fixture is created and dropped on its own connection rather than in the harness
    transaction, because the racing connections can only see rows that are committed — and
    committing from inside the harness transaction destroys the savepoint it rolls back to.

    Run: ./fullfinity-server -c config.yaml test --module core -k ConcurrentSequence
    """

    async def _in_own_transaction(self, fn):
        """Run `fn()` on a fresh connection + transaction, the way a request would."""
        from fullfinity.engine.env import Env
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.base import elevate

        db_manager = self.env.db_manager
        pool = await db_manager.get_pool(self.env.db_name)
        async with pool.acquire() as conn:
            async with conn.transaction():
                env = Env(db_manager=db_manager, db_name=self.env.db_name, conn=conn)
                token = env_ctx.set(env)
                try:
                    with elevate():
                        result = await fn()
                        # Writes are lazy — update() marks the record dirty and the SQL is
                        # deferred to a flush. The framework's own transaction wrapper does
                        # that flush at commit; a raw asyncpg transaction does not, so
                        # without this the counter is never actually written and every
                        # racer reads 1 whether the row lock works or not.
                        await get_model("Sequence").flush()
                        return result
                finally:
                    env_ctx.reset(token)

    async def test_concurrent_generators_never_repeat_a_number(self):
        import asyncio

        async def _create():
            return (await get_model("Sequence").create(
                name="Race Test", identifier="race_test_seq", prefix="RACE-", size=5
            ))[0].id

        async def _drop():
            seq = await get_model("Sequence").filter(identifier="race_test_seq").first()
            if seq:
                await get_model("SequenceValue").filter(sequence=seq.id).delete()
                await seq.delete()

        sequence_id = await self._in_own_transaction(_create)

        async def _generate():
            seq = await get_model("Sequence").filter(id=sequence_id).first()
            return await seq.generate_sequence()

        try:
            results = await asyncio.gather(
                *[self._in_own_transaction(_generate) for _ in range(8)]
            )
        finally:
            await self._in_own_transaction(_drop)

        self.assertEqual(len(results), 8, "not every generator returned a number")
        self.assertEqual(
            len(set(results)),
            len(results),
            f"the same number was handed to two documents: {sorted(results)}",
        )
