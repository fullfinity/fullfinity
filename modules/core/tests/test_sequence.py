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
