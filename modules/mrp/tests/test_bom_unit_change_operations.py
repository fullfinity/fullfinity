# SPDX-License-Identifier: Apache-2.0
"""An operation's Duration per Unit follows the bill's unit.

It is per one unit OF THE BILL, so a bill moved from Units to Dozens takes twelve times
as long per unit; setup and cleanup, once per run, do not move.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k test_bom_unit_change_operations
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestBomUnitChangeOperations(TestCase):
    async def test_duration_per_unit_scales_and_setup_does_not(self):
        UoM = get_model("UoM")
        units = await get_model("UoMCategory").filter(name="Units").first()
        unit = await UoM.filter(identifier="uom_unit").first()
        dozen = await UoM.create(name="Op Dozen", category=units, factor=12.0, is_base_uom=False,
                                 rounding=0.01)
        desk = await get_model("Product").create(name="Op Desk", uom=unit)
        bom = (await get_model("Bom").create(product=desk.id, quantity=1.0, uom=unit.id))[0]
        center = await get_model("WorkCenter").create(name="Op Bench", capacity=1.0)
        op = (await get_model("BomOperation").create(
            bom=bom.id, name="Assemble", work_center=center.id, setup_time=10.0,
            duration_per_unit=5.0, cleanup_time=3.0,
        ))[0]

        await bom.update(uom=dozen.id)

        op = await get_model("BomOperation").filter(id=op.id).get()
        self.assertEqual(op.duration_per_unit, 60.0)
        self.assertEqual(op.setup_time, 10.0)
        self.assertEqual(op.cleanup_time, 3.0)
