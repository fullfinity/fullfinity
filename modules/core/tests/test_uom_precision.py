# SPDX-License-Identifier: Apache-2.0
"""A unit's rounding must be fine enough to hold one step of its category's base unit.

Stock is counted in the base unit and converted into larger ones wherever a document is
written in them. Dozens rounding to whole dozens turned a 22-unit pick into 2 Dozens and a
2-unit shortfall into 0 Dozens, with nothing raised. The unit form refuses such a rounding,
and `refine_coarse_unit_roundings` repairs a database that saved one earlier.

Run:
    ./fullfinity-server -c config.yaml test --module core -k test_uom_precision
"""
import uuid

from fullfinity.engine.base import ValidationError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import refine_coarse_unit_roundings


class TestUomPrecision(TestCase):
    async def _category(self):
        UoM = get_model("UoM")
        category = (await get_model("UoMCategory").create(name=f"Prec {uuid.uuid4().hex[:6]}"))[0]
        base = (await UoM.create(name="Piece", category=category.id, factor=1.0, rounding=1.0, is_base_uom=True))[0]
        return category, base

    async def test_a_dozen_rounding_to_whole_dozens_is_refused(self):
        category, _ = await self._category()
        UoM = get_model("UoM")
        with self.assertRaises(ValidationError):
            await UoM.create(name="Dozen", category=category.id, factor=12.0, rounding=1.0)
        dozen = (await UoM.create(name="Dozen", category=category.id, factor=12.0, rounding=0.01))[0]
        with self.assertRaises(ValidationError):
            await dozen.update(rounding=1.0)

    async def test_the_default_rounding_is_never_refused(self):
        """A unit created without touching rounding (0.001, like its base) holds one base
        unit easily: thousandths of a base unit are the base's precision, not this check's."""
        UoM = get_model("UoM")
        category = (await get_model("UoMCategory").create(name=f"Dflt {uuid.uuid4().hex[:6]}"))[0]
        await UoM.create(name="Each", category=category.id, factor=1.0, is_base_uom=True)
        box = (await UoM.create(name="Box of 10", category=category.id, factor=10.0))[0]
        self.assertIsNotNone(box.id)

    async def test_a_base_change_that_breaks_a_unit_is_refused(self):
        """A base counted in steps of 5 lets a Case of 12 round to 0.4 (5/12 ≈ 0.42); counting
        the base one by one tightens that to 1/12, which 0.4 cannot hold."""
        UoM = get_model("UoM")
        category = (await get_model("UoMCategory").create(name=f"Step {uuid.uuid4().hex[:6]}"))[0]
        base = (await UoM.create(name="Piece", category=category.id, factor=1.0, rounding=5.0, is_base_uom=True))[0]
        await UoM.create(name="Case", category=category.id, factor=12.0, rounding=0.4)
        with self.assertRaises(ValidationError):
            await base.update(rounding=1.0)

    async def test_a_subdivision_is_never_limited(self):
        """A unit smaller than the base (factor below 1) holds a base step at any rounding
        a person would write."""
        category, _ = await self._category()
        half = (await get_model("UoM").create(name="Half", category=category.id, factor=0.5, rounding=1.0))[0]
        self.assertIsNotNone(half.id)

    async def test_shipped_units_all_pass(self):
        """Every shipped unit already satisfies the bound, so touching one raises nothing."""
        UoM = get_model("UoM")
        for identifier in ("uom_dozen", "uom_g", "uom_cm", "uom_ml", "uom_minute"):
            unit = await UoM.filter(identifier=identifier).first()
            await unit.update(rounding=unit.rounding)

    async def test_migration_refines_a_coarse_unit(self):
        UoM = get_model("UoM")
        await UoM.flush("UoM")
        await self.env.conn.execute("UPDATE uom SET rounding = 1 WHERE identifier = 'uom_dozen'")

        await refine_coarse_unit_roundings(self.env)

        rounding = await self.env.conn.fetchval("SELECT rounding FROM uom WHERE identifier = 'uom_dozen'")
        self.assertAlmostEqual(rounding, 0.01, places=9)
        # A second run changes nothing.
        await refine_coarse_unit_roundings(self.env)
        rounding = await self.env.conn.fetchval("SELECT rounding FROM uom WHERE identifier = 'uom_dozen'")
        self.assertAlmostEqual(rounding, 0.01, places=9)

    async def test_a_base_change_does_not_refuse_a_unit_already_out_of_bound(self):
        """An upgrade replays older fixes to the base unit through the ORM; a unit that was
        already too coarse is repaired by its own migration, not a reason to refuse those."""
        category, base = await self._category()
        UoM = get_model("UoM")
        crate = (await UoM.create(name="Crate", category=category.id, factor=12.0, rounding=0.01))[0]
        await UoM.flush("UoM")
        await self.env.conn.execute("UPDATE uom SET rounding = 1 WHERE id = $1", crate.id)
        self.env.invalidate_cached("UoM", crate.id)
        base = await UoM.filter(id=base.id).first()
        await base.update(rounding=2.0)  # coarser: breaks nothing new
        await base.update(rounding=1.0)  # finer, but Crate was out of bound already
