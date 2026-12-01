# SPDX-License-Identifier: Apache-2.0
"""What a collection read IS, and what a UI effect may do to one.

Reading a `OneToMany`/`ManyToMany` hands back the rows as they stand, rebuilt from the
page's join index on every access. That is invisible until something mutates the result:
the mutation lands on a throwaway, and neither the form nor the save ever hears about it.

It used to be silent, and — worse — silent only half the time. A record the form had not
saved yet holds its posted rows directly, so `record.lines.append(row)` worked there and
vanished on a saved record: the developer's first test is the one that passes. These pin
all three shapes at once, because the rule is only learnable as a contrast.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k collection_reads
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.testing import TestCase


class CollectionReadTest(TestCase):
    async def _grid(self, rows=2):
        grid = (await get_model("OrmGrid").create(name="G"))[0]
        await get_model("OrmGridLine").create(
            [{"grid": grid.id, "name": "L%d" % i} for i in range(rows)]
        )
        fresh = await get_model("OrmGrid").filter(id=grid.id).first()
        await fresh.fetch_related("lines")
        return fresh

    async def test_the_read_is_a_snapshot_not_the_collection(self):
        grid = await self._grid()
        self.assertIsNot(
            grid.lines,
            grid.lines,
            "two reads returned the same object — if the read is ever stabilised, the "
            "mutation guard below is no longer the only thing keeping an append honest, "
            "and the rule this file pins should be revisited rather than deleted",
        )

    async def test_mutating_a_read_raises_rather_than_being_discarded(self):
        grid = await self._grid()
        row = await get_model("OrmGridLine").new({"name": "X"}, False)
        for mutate in (
            lambda c: c.append(row),
            lambda c: c.extend([row]),
            lambda c: c.insert(0, row),
            lambda c: c.pop(),
            lambda c: c.clear(),
            lambda c: c.sort(key=lambda r: r.name),
            lambda c: c.reverse(),
            lambda c: c.__setitem__(0, row),
            lambda c: c.__delitem__(0),
        ):
            with self.assertRaises(ORMError):
                mutate(grid.lines)

    async def test_the_rows_inside_stay_writable(self):
        """Not a general immutable list — the ROWS are live records."""
        grid = await self._grid()
        grid.lines[0].name = "written"
        self.assertEqual(grid.lines[0].name, "written")

    async def test_an_effect_that_mutates_the_read_raises(self):
        grid = await self._grid()
        grid.mutate_token = "go"
        with self.assertRaises(ORMError):
            await grid.trigger_ui_effects("mutate_token")

    async def test_a_same_length_replacement_is_reported(self):
        """Different objects, same count — the case a length check alone would miss."""
        grid = await self._grid(rows=2)
        grid.replace_token = "go"
        grid, changed = await grid.trigger_ui_effects("replace_token")
        self.assertEqual([line.name for line in grid.lines], ["R0", "R1"])
        self.assertIn(
            "lines", changed, "the rebuilt grid never reached the form"
        )

    async def test_an_in_place_edit_to_a_surviving_row_is_reported(self):
        """A value moved on a row the form already holds reaches the form.

        It used not to: a collection was reported by structure alone, so an effect that
        repriced the lines left the browser showing the old prices against the new total,
        and the save sent them back unchanged. Each line's values are compared now.
        """
        grid = await self._grid()
        grid.edit_token = "go"
        grid, changed = await grid.trigger_ui_effects("edit_token")
        self.assertEqual([line.name for line in grid.lines], ["edited", "edited"])
        self.assertIn("lines", changed)

    async def test_what_depends_on_the_edit_follows_it(self):
        """An assignment inside an effect is a change like a write: the line's own
        calculated field recomputes from it, and the parent's rollup over that follows."""
        grid = await self._grid()
        grid.edit_token = "go"
        grid, changed = await grid.trigger_ui_effects("edit_token")
        self.assertEqual([line.label for line in grid.lines], ["EDITED", "EDITED"])
        self.assertEqual(grid.names, "EDITED, EDITED")
        self.assertIn("names", changed)

    async def test_rows_left_as_they_were_are_not_reported(self):
        """Values compared, not touched-ness: rewriting a row to what it already held is no
        change, so a form is not sent its whole grid on every effect."""
        grid = await self._grid()
        for line in grid.lines:
            line.name = "edited"
        grid.edit_token = "go"
        grid, changed = await grid.trigger_ui_effects("edit_token")
        self.assertNotIn("lines", changed)

    async def test_an_edit_made_by_a_chained_effect_is_reported(self):
        """Effect A only sets a field; effect B, fired by that field, edits the lines."""
        grid = await self._grid()
        grid.chain_token = "go"
        grid, changed = await grid.trigger_ui_effects("chain_token")
        self.assertEqual(grid.names, "EDITED, EDITED")
        self.assertIn("lines", changed)
        self.assertIn("names", changed)

    async def test_an_edit_made_inside_a_called_method_is_reported(self):
        """Writes are seen where they happen, whichever function made them."""
        grid = await self._grid()
        grid.helper_token = "go"
        grid, changed = await grid.trigger_ui_effects("helper_token")
        self.assertEqual(grid.names, "VIA HELPER, VIA HELPER")
        self.assertIn("lines", changed)

    async def test_an_edit_two_levels_down_is_reported_and_followed(self):
        """A grandchild row's value moves: its own calculation, its line's total over it, and
        the grid's total over the lines all follow, and the grid's lines are reported."""
        grid = await self._grid(rows=2)
        lines = await get_model("OrmGridLine").filter(grid=grid.id).all()
        await get_model("OrmGridSubline").create(
            [{"line": line.id, "amount": 1.0} for line in lines]
        )
        grid = await get_model("OrmGrid").filter(id=grid.id).first()
        await grid.fetch_related("lines", "lines__sublines")
        grid.deep_token = "go"
        grid, changed = await grid.trigger_ui_effects("deep_token")
        self.assertEqual([sub.doubled for line in grid.lines for sub in line.sublines], [4.0, 4.0])
        self.assertEqual([line.sub_total for line in grid.lines], [4.0, 4.0])
        self.assertEqual(grid.sub_total, 8.0)
        self.assertIn("lines", changed)
        self.assertIn("sub_total", changed)

    async def test_an_in_place_json_edit_on_a_row_is_reported(self):
        """`line.data["k"] = v` assigns nothing, so no setter sees it — it is still a change."""
        grid = await self._grid()
        grid.json_token = "go"
        grid, changed = await grid.trigger_ui_effects("json_token")
        self.assertEqual([line.data for line in grid.lines], [{"seen": True}, {"seen": True}])
        self.assertIn("lines", changed)

    async def test_an_in_place_json_edit_on_the_record_is_reported(self):
        grid = await self._grid()
        grid.own_json_token = "go"
        grid, changed = await grid.trigger_ui_effects("own_json_token")
        self.assertEqual(grid.settings, {"seen": True})
        self.assertIn("settings", changed)

    async def test_rows_an_effect_creates_are_calculated(self):
        """`new(..., init_mode=False)` skips a row's own effects — and used to skip its
        calculations with them, so every effect building rows had to call them by hand.
        They are calculated as a create would; a value supplied for an editable
        calculation stands."""
        grid = await self._grid()
        grid.create_token = "go"
        grid, changed = await grid.trigger_ui_effects("create_token")
        self.assertEqual([line.label for line in grid.lines], ["N0", "N1"])
        self.assertEqual([line.code for line in grid.lines], ["n0", "KEPT"])
        self.assertEqual(grid.names, "N0, N1")
        self.assertIn("lines", changed)
