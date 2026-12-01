# SPDX-License-Identifier: Apache-2.0
"""What `replace_filter` replaces — including when there is nothing to replace it with.

A caller that has already resolved which records to show passes `replace_filter=True` so the
action's own filter is not ANDed on top of a set it has already decided. "Every one of them"
is such a set, and the fallback that treated an absent filter as "use the action's" is how a
question about all sales orders got answered by the Quotes action and came back empty.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k action_filter_replacement
"""

from fullfinity.engine.action_builder import get_action
from fullfinity.engine.testing import TestCase

# Ships in core's actions.yaml with a filter of its own, which is what makes it useful here.
ACTION = "message_queue_action"
OWN_FILTER = "Q(direction='Outbound')"
CALLER_FILTER = "Q(state='Sent')"


class TestActionFilterReplacement(TestCase):
    async def test_the_action_keeps_its_own_filter_when_none_is_offered(self):
        action = await get_action(identifier=ACTION)
        self.assertEqual(action["global_filter"], OWN_FILTER)

    async def test_narrowing_ands_onto_the_action(self):
        """The default: a caller narrowing a worklist means "within this action"."""
        action = await get_action(identifier=ACTION, global_filter=CALLER_FILTER)
        self.assertIn(OWN_FILTER, action["global_filter"])
        self.assertIn(CALLER_FILTER, action["global_filter"])

    async def test_a_resolved_set_replaces_the_action_filter(self):
        action = await get_action(
            identifier=ACTION, global_filter=CALLER_FILTER, replace_filter=True
        )
        self.assertEqual(action["global_filter"], CALLER_FILTER)

    async def test_a_resolved_set_of_everything_replaces_it_with_nothing(self):
        """The case that was wrong. Falling back to the action's filter here narrows an
        answer the caller had already decided was unfiltered — silently, and to whichever
        action happened to be registered first for the model."""
        action = await get_action(identifier=ACTION, replace_filter=True)
        self.assertIsNone(action["global_filter"])
