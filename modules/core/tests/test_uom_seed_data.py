# SPDX-License-Identifier: Apache-2.0
"""Tests for the shipped Units of Measure and the migration that corrects them.

The seeded metric units shipped with inverted conversion factors (Gram 1000
instead of 0.001), which turned every gram/centimeter/milliliter conversion into
a three-orders-of-magnitude error. These pin both the corrected seed data and the
`correct_seeded_uom_factors` migration that repairs an existing database.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k "test_uom"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import UserError, ValidationError, get_model
from fullfinity.modules.core.migrations import correct_seeded_uom_factors, make_unit_uom_whole


async def _legacy(env, identifier, **columns):
    """Put a unit into a state an older release saved, behind the ORM.

    Several of these states (Gram at factor 1000, Units at 0.001) are ones the unit form now
    refuses, which is the point: the migrations exist to repair rows written before it did.
    """
    UoM = get_model("UoM")
    await UoM.flush("UoM")
    sets = ", ".join(f"{name} = ${i}" for i, name in enumerate(columns, start=2))
    unit_id = await env.conn.fetchval(
        f"UPDATE uom SET {sets} WHERE identifier = $1 RETURNING id", identifier, *columns.values()
    )
    env.invalidate_cached("UoM", unit_id)


# identifier -> (factor, rounding)
EXPECTED = {
    "uom_kg": (1.0, 0.001),
    "uom_g": (0.001, 0.01),
    "uom_m": (1.0, 0.001),
    "uom_cm": (0.01, 0.01),
    "uom_l": (1.0, 0.001),
    "uom_ml": (0.001, 0.01),
    "uom_unit": (1.0, 1.0),
    "uom_dozen": (12.0, 0.01),
    "uom_hour": (1.0, 0.01),
    "uom_minute": (0.0166666667, 0.01),
}


class TestSeededUoMs(TestCase):
    """The shipped units convert correctly out of the box."""

    async def test_seeded_factors_and_rounding(self):
        UoM = get_model("UoM")
        for identifier, (factor, rounding) in EXPECTED.items():
            uom = await UoM.filter(identifier=identifier).first()
            self.assertIsNotNone(uom, f"{identifier} is not seeded")
            self.assertAlmostEqual(uom.factor, factor, places=6, msg=identifier)
            self.assertAlmostEqual(uom.rounding, rounding, places=6, msg=identifier)

    async def test_gram_converts_to_kilogram(self):
        """500 g is half a kilo — not 500 000 of them."""
        UoM = get_model("UoM")
        gram = await UoM.filter(identifier="uom_g").first()
        kg = await UoM.filter(identifier="uom_kg").first()
        self.assertAlmostEqual(await gram.convert(500, kg), 0.5, places=3)
        self.assertAlmostEqual(await kg.convert(2, gram), 2000.0, places=1)

    async def test_dozen_converts_both_ways(self):
        """The only seeded unit LARGER than its base — every other one is a subdivision.

        Until Dozen shipped, no seeded unit had a factor above 1, so nothing exercised the
        multiply direction and no test in the suite could be written against it. The
        category also had exactly one unit, which made it the one category incapable of
        converting at all.
        """
        UoM = get_model("UoM")
        dozen = await UoM.filter(identifier="uom_dozen").first()
        unit = await UoM.filter(identifier="uom_unit").first()

        self.assertAlmostEqual(await dozen.convert(2, unit), 24.0, places=3)
        self.assertAlmostEqual(await unit.convert(36, dozen), 3.0, places=3)

    async def test_a_part_dozen_still_lands_on_whole_units(self):
        """Rounding is the target's, so the discrete side stays discrete.

        Seven units is not a whole number of dozens. Dozen's fine rounding lets it be
        expressed, and Unit's `rounding: 1` is what puts it back as 7 rather than a
        fraction of an item nobody can pick.
        """
        UoM = get_model("UoM")
        dozen = await UoM.filter(identifier="uom_dozen").first()
        unit = await UoM.filter(identifier="uom_unit").first()

        as_dozens = await unit.convert(7, dozen)
        self.assertAlmostEqual(as_dozens, 0.58, places=2)
        self.assertEqual(await dozen.convert(as_dozens, unit), 7.0)

    async def test_minute_converts_to_hour(self):
        UoM = get_model("UoM")
        minute = await UoM.filter(identifier="uom_minute").first()
        hour = await UoM.filter(identifier="uom_hour").first()

        self.assertAlmostEqual(await minute.convert(90, hour), 1.5, places=2)
        self.assertAlmostEqual(await hour.convert(2, minute), 120.0, places=1)

    async def test_centimeter_and_milliliter_convert(self):
        UoM = get_model("UoM")
        cm = await UoM.filter(identifier="uom_cm").first()
        meter = await UoM.filter(identifier="uom_m").first()
        ml = await UoM.filter(identifier="uom_ml").first()
        liter = await UoM.filter(identifier="uom_l").first()
        self.assertAlmostEqual(await cm.convert(250, meter), 2.5, places=3)
        self.assertAlmostEqual(await ml.convert(750, liter), 0.75, places=3)


class TestUoMSeedMigration(TestCase):
    """The data migration repairs a database that still holds the wrong values."""

    async def test_migration_corrects_inverted_factors(self):
        UoM = get_model("UoM")
        await _legacy(self.env, "uom_g", factor=1000.0, rounding=0.001)
        await _legacy(self.env, "uom_unit", rounding=0.001)

        await correct_seeded_uom_factors(self.env)

        gram = await UoM.filter(identifier="uom_g").first()
        unit = await UoM.filter(identifier="uom_unit").first()
        self.assertAlmostEqual(gram.factor, 0.001, places=6)
        self.assertAlmostEqual(gram.rounding, 0.01, places=6)
        self.assertAlmostEqual(unit.rounding, 0.01, places=6)

    async def test_migration_keeps_a_tailored_uom(self):
        """An installation that set its own values keeps them."""
        UoM = get_model("UoM")
        gram = await UoM.filter(identifier="uom_g").first()
        await gram.update(factor=0.001, rounding=0.0001)

        await correct_seeded_uom_factors(self.env)

        gram = await UoM.filter(identifier="uom_g").first()
        self.assertAlmostEqual(gram.factor, 0.001, places=6)
        self.assertAlmostEqual(gram.rounding, 0.0001, places=6)

    async def test_unit_is_a_whole_number(self):
        """A Unit counts discrete things — there is no hundredth of one."""
        UoM = get_model("UoM")
        unit = await UoM.filter(identifier="uom_unit").first()
        self.assertAlmostEqual(unit.rounding, 1.0, places=6)
        self.assertAlmostEqual(unit.round_qty(19.08), 19.0, places=6)

    async def test_migration_is_idempotent(self):
        UoM = get_model("UoM")
        await correct_seeded_uom_factors(self.env)
        await correct_seeded_uom_factors(self.env)
        for identifier, (factor, rounding) in EXPECTED.items():
            uom = await UoM.filter(identifier=identifier).first()
            self.assertAlmostEqual(uom.factor, factor, places=6, msg=identifier)
            self.assertAlmostEqual(uom.rounding, rounding, places=6, msg=identifier)


class TestUnitWholeNumberMigration(TestCase):
    """`make_unit_uom_whole` lifts a database off the shipped 0.01 step."""

    async def test_migration_rounds_unit_to_whole(self):
        UoM = get_model("UoM")
        await _legacy(self.env, "uom_unit", rounding=0.01)

        await make_unit_uom_whole(self.env)

        unit = await UoM.filter(identifier="uom_unit").first()
        self.assertAlmostEqual(unit.rounding, 1.0, places=6)

    async def test_migration_keeps_a_deliberate_step(self):
        """An installation that genuinely sells half-units keeps its choice."""
        UoM = get_model("UoM")
        unit = await UoM.filter(identifier="uom_unit").first()
        await unit.update(rounding=0.5)

        await make_unit_uom_whole(self.env)

        unit = await UoM.filter(identifier="uom_unit").first()
        self.assertAlmostEqual(unit.rounding, 0.5, places=6)

    async def test_migration_is_idempotent(self):
        UoM = get_model("UoM")
        await make_unit_uom_whole(self.env)
        await make_unit_uom_whole(self.env)
        unit = await UoM.filter(identifier="uom_unit").first()
        self.assertAlmostEqual(unit.rounding, 1.0, places=6)


class TestUoMChainedMigrations(TestCase):
    """Replayed in ledger order, the two UoM data migrations agree on the endpoint.

    A database old enough to still hold the field's blanket 0.001 runs id 18 (-> 0.01)
    and then id 19 (-> 1), landing exactly where a fresh install's seed puts it.
    """

    async def test_old_database_replays_to_the_seeded_value(self):
        UoM = get_model("UoM")
        await _legacy(self.env, "uom_unit", rounding=0.001)

        await correct_seeded_uom_factors(self.env)
        await make_unit_uom_whole(self.env)

        unit = await UoM.filter(identifier="uom_unit").first()
        self.assertAlmostEqual(unit.rounding, EXPECTED["uom_unit"][1], places=6)


class TestUoMFactorMustBePositive(TestCase):
    """A zero factor is refused, not read as 1.0.

    `convert_*_base` used to read the factor as `factor or 1.0`, so a unit saved with 0
    converted 1:1 and its documented "raises on a zero factor" could never fire.
    """

    async def test_zero_or_negative_factor_is_refused_at_the_write(self):
        UoM = get_model("UoM")
        with self.assertRaises(ValidationError):
            await UoM.create(name="Broken Unit", factor=0)
        unit = await UoM.create(name="Crate", factor=6)
        with self.assertRaises(ValidationError):
            await unit.update(factor=-2)

    async def test_a_stored_zero_factor_raises_instead_of_converting(self):
        UoM = get_model("UoM")
        unit = await UoM.create(name="Legacy Crate", factor=6)
        # A row saved before the write check existed: put the 0 in behind the ORM.
        await self.env.conn.execute("UPDATE uom SET factor = 0 WHERE id = $1", unit.id)
        self.env.invalidate_cached("UoM", unit.id)
        unit = await UoM.filter(id=unit.id).first()
        with self.assertRaises(UserError):
            unit.convert_from_base(12)
        with self.assertRaises(UserError):
            unit.convert_to_base(2)
