# SPDX-License-Identifier: Apache-2.0
"""A Kanban's `order_by` (the board's own order, in place of the model's) is checked at save.

A key naming no field would only fail once someone opened the board; one naming a field the
model does not store cannot be sorted by; and on a PIPELINE — cards dragged between ordered
lanes and placed within them — any order but `sequence` would override where a dropped card
was put, so every placement slid back on the next read with nothing raised.

Run with:
    ./fullfinity-server -c config.yaml test --module boards -k test_board_order_validation
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase


class TestBoardOrderValidation(TestCase):
    async def _save(self, identifier, root, model="BoardCard"):
        arch = [{"type": "row", **root, "content": [{"type": "field", "name": "name"}]}]
        return await get_model("UiView").create(
            name=identifier, identifier=identifier, type="Kanban", model=model, arch=arch,
        )

    async def _refused(self, identifier, root):
        with self.assertRaises(UserError) as caught:
            await self._save(identifier, root)
        return str(caught.exception)

    async def test_a_board_without_lanes_takes_an_order(self):
        await self._save("probe_order_ok", {"order_by": ["name ASC", "id DESC"]})

    async def test_an_unknown_field_is_refused(self):
        self.assertIn("nmae", await self._refused("probe_order_typo", {"order_by": ["nmae ASC"]}))

    async def test_a_bad_direction_is_refused(self):
        self.assertIn("name UP", await self._refused("probe_order_dir", {"order_by": ["name UP"]}))

    async def test_a_field_not_stored_is_refused(self):
        self.assertIn("is_done", await self._refused("probe_order_calc", {"order_by": ["is_done ASC"]}))

    async def test_a_pipeline_is_refused_an_order(self):
        message = await self._refused(
            "probe_order_pipeline", {"drag_fields": ["column"], "order_by": ["name ASC"]}
        )
        self.assertIn("pipeline", message)
