# SPDX-License-Identifier: Apache-2.0
"""A card dropped into a pipeline lane stays where it was put.

The pipeline board writes the stage on drop and the position through the resequence
endpoint. For as long as the board existed, `CrmLead` had nowhere to keep that position,
so the next read sorted every lane by creation order and the card the user had just
placed slid somewhere else — silently, with the toast saying "updated".

Two facts pinned here, both invisible to a unit test of either side alone:

* the lead's default order LEADS with the position, and a new lead (position 0) sorts
  above every placed one — what was just created is at the top until someone moves it;
* an untouched lane is renumbered in the order the board SHOWS it — the model's own
  `_order_by`, newest first among ties — not `id ASC`. Numbering it the other way turned
  the first drop into a reversal of the whole lane, with the dropped card at the wrong end.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class PipelineCardPositionTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        Stage = get_model("CrmStage")
        cls.stage = (await Stage.create(name="Position Probe", sequence=99))[0]
        Lead = get_model("CrmLead")
        cls.first, cls.second, cls.third = await Lead.create([
            {"name": "Oldest", "stage": cls.stage.id},
            {"name": "Middle", "stage": cls.stage.id},
            {"name": "Newest", "stage": cls.stage.id},
        ])

    async def _lane(self):
        Lead = get_model("CrmLead")
        return [row.name for row in await Lead.filter(stage__id=self.stage.id).all()]

    async def _drop(self, moved, after):
        from fullfinity.engine.api.api import resequence_records

        stage_id = self.stage.id

        class _Request:
            async def json(self):
                return {
                    "dropped_column_id": moved,
                    "after_column_id": after,
                    "sequence_field": "sequence",
                    "scope_filter": f"Q(stage__id={stage_id})",
                }

        await resequence_records(_Request(), "CrmLead")

    async def test_an_untouched_lane_lists_newest_first(self):
        self.assertEqual(await self._lane(), ["Newest", "Middle", "Oldest"])

    async def test_a_drop_lands_where_it_was_put_and_moves_nothing_else(self):
        # The board shows Newest, Middle, Oldest. Drag Oldest to just under Newest.
        await self._drop(self.first.id, after=self.third.id)
        self.assertEqual(await self._lane(), ["Newest", "Oldest", "Middle"])

        # And to the top.
        await self._drop(self.second.id, after=None)
        self.assertEqual(await self._lane(), ["Middle", "Newest", "Oldest"])

    async def test_a_new_lead_lands_at_the_top_of_a_placed_lane(self):
        await self._drop(self.first.id, after=None)
        self.assertEqual(await self._lane(), ["Oldest", "Newest", "Middle"])
        Lead = get_model("CrmLead")
        await Lead.create(name="Just Made", stage=self.stage.id)
        self.assertEqual(await self._lane(), ["Just Made", "Oldest", "Newest", "Middle"])
