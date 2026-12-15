# SPDX-License-Identifier: Apache-2.0
"""A computed field with a `setter` is written THROUGH the setter — on every write path.

`OrmFlags.doubled` is `number_default * 2`; its setter writes `number_default = doubled / 2`.
Only save() used to run setters: update() — which every form grid save reaches through an
O2M `edit` command — dropped the value without a word, and a form edit never ran it either,
so the source field only moved after a save, if at all.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k setters
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSetters(TestCase):
    async def _flags(self, **vals):
        return (await get_model("OrmFlags").create(name="Setter", **vals))[0]

    async def _column(self, record_id, column):
        Flags = get_model("OrmFlags")
        await Flags.flush()
        row = await self.env.conn.fetchrow(
            f'SELECT "{column}" FROM "{Flags._table_name}" WHERE id = $1', record_id
        )
        return row[column]

    async def test_update_runs_the_setter(self):
        record = await self._flags(number_default=3)
        await record.update(doubled=20)
        self.assertEqual(await self._column(record.id, "number_default"), 10)
        self.assertEqual(await self._column(record.id, "doubled"), 20)

    async def test_bulk_update_runs_the_setter_for_every_record(self):
        Flags = get_model("OrmFlags")
        first, second = await self._flags(number_default=1), await self._flags(number_default=2)
        await Flags.update([first, second], doubled=14)
        self.assertEqual(await self._column(first.id, "number_default"), 7)
        self.assertEqual(await self._column(second.id, "number_default"), 7)

    async def test_a_source_field_written_in_the_same_call_wins(self):
        """The caller naming the source field directly is the more specific answer."""
        record = await self._flags(number_default=3)
        await record.update(doubled=20, number_default=4)
        self.assertEqual(await self._column(record.id, "number_default"), 4)

    async def test_other_fields_in_the_same_call_are_written(self):
        record = await self._flags(number_default=3)
        await record.update(doubled=20, name="Renamed")
        self.assertEqual(await self._column(record.id, "name"), "Renamed")
        self.assertEqual(await self._column(record.id, "number_default"), 10)

    async def test_a_form_edit_runs_the_setter_and_reports_the_source(self):
        Flags = get_model("OrmFlags")
        record = await self._flags(number_default=3)
        # `False`: a field edit, not a new form opening — what the form's own call passes.
        on_form = await Flags.new({"id": record.id, "name": "Setter", "number_default": 3, "doubled": 30}, False)
        on_form, changed = await on_form.trigger_ui_effects("doubled")
        self.assertEqual(on_form.number_default, 15)
        self.assertIn("number_default", changed)
        # Nothing was saved: a form edit is in memory until the user saves.
        self.assertEqual(await self._column(record.id, "number_default"), 3)

    async def test_create_runs_the_setter(self):
        record = await self._flags(doubled=18)
        self.assertEqual(await self._column(record.id, "number_default"), 9)
