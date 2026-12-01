# SPDX-License-Identifier: Apache-2.0
"""A filtered board draws only the lanes it can actually fill.

An empty lane per Selection choice is right for an unfiltered board — a state nothing is in
yet still belongs on the wall. It is wrong the moment the query itself excludes that state:
the Sales Orders screen filters to Confirmed/Done, so grouping by `state` drew Quote, Sent and
Cancelled as columns nothing could ever appear in, and dragging a card into one made it vanish
from the board it was dropped on.

Nothing raises when this goes wrong — the board renders, with dead columns — so the rule is
pinned here. The conservative half matters as much as the useful half: only an AND-conjunct
reading the group field alone may rule a lane out. A conjunct that also reads another column
(an OR mixing fields included) must leave every lane alone, because judging a choice against
it would evaluate False for all of them and hand back a board with no columns at all.
"""

from fullfinity.engine.testing import TestCase


class ReachableSelectionLanesTest(TestCase):
    CHOICES = ["Quote", "Sent", "Confirmed", "Done", "Cancelled"]

    def _lanes(self, filter_str, choices=None):
        from fullfinity.engine.api.api import _reachable_selection_choices

        return _reachable_selection_choices(choices or self.CHOICES, "state", filter_str)

    async def test_a_filter_on_the_group_field_drops_the_unreachable_lanes(self):
        self.assertEqual(
            self._lanes("Q(state__in=['Confirmed','Done'])"), ["Confirmed", "Done"]
        )
        self.assertEqual(self._lanes("Q(state='Quote')"), ["Quote"])

    async def test_an_unfiltered_board_keeps_every_lane(self):
        self.assertEqual(self._lanes(None), self.CHOICES)
        self.assertEqual(self._lanes(""), self.CHOICES)

    async def test_a_filter_on_ANOTHER_field_leaves_the_lanes_alone(self):
        # It says nothing about which states are reachable, and judging a choice against it
        # would drop every lane.
        self.assertEqual(self._lanes("Q(is_template=False)"), self.CHOICES)

    async def test_a_mixed_AND_filter_judges_only_its_group_field_conjuncts(self):
        # A row is on the board only if every conjunct holds, so the clause on `state` rules
        # lanes out on its own; the clause on another column is simply not judged.
        self.assertEqual(
            self._lanes("Q(state__in=['Confirmed']) & Q(is_template=False)"), ["Confirmed"]
        )
        # A default filter AND an action filter, nested: the board Work Orders draws.
        self.assertEqual(
            self._lanes(
                "(Q(updated_date__gte='2026-01-01') & Q(state__neq='Quote'))"
                " & (Q(is_template=False) & Q(state__neq='Cancelled'))"
            ),
            ["Sent", "Confirmed", "Done"],
        )
        # Two conditions in one Q are two conjuncts too.
        self.assertEqual(self._lanes("Q(state='Done', is_template=False)"), ["Done"])

    async def test_an_OR_mixing_fields_leaves_the_lanes_alone(self):
        # A Quote can be on this board through the other branch, so no choice is ruled out.
        self.assertEqual(
            self._lanes("Q(state__in=['Confirmed']) | Q(is_template=False)"), self.CHOICES
        )

    async def test_an_unparseable_filter_never_empties_the_board(self):
        self.assertEqual(self._lanes("this is not a Q expression"), self.CHOICES)
