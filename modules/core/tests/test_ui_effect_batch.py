# SPDX-License-Identifier: Apache-2.0
"""One request can derive many records.

A single user action can complete several rows at once — a wizard that answers with a line
per combination ordered is the case this exists for — and each of those rows still has to
run its own effects. Sent one at a time the cost of the answer grew with its size: twenty
lines meant twenty round trips, and on a real network the round trip dominates everything
the server then does.

The batch must be the SAME code as the single record, not a parallel path: two
implementations of "what does this effect change" would be free to disagree, and neither
would raise when they did. So the pinning here is an equivalence — batch of N equals N
singles, in order.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k ui_effect_batch
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import *


class _Request:
    """The endpoint reads a JSON body and, optionally, timing state. Nothing else."""

    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class UiEffectBatchTest(TestCase):
    async def _effect(self, payload):
        from fullfinity.engine.api.api import perform_ui_effect

        return await perform_ui_effect(_Request(payload), "Contact")

    async def test_a_batch_answers_one_result_per_record_in_order(self):
        # Contact's effect clears `parent` when the entity type is Company, so each record
        # has a visibly different answer and their order cannot be guessed.
        parent = await get_model("Contact").create(name="Batch Parent", entity_type="Company")

        result = await self._effect({
            "init_mode": False,
            "records": [
                {"field_name": "entity_type",
                 "vals": {"name": "A", "entity_type": "Company",
                          "parent": {"id": parent[0].id}}},
                {"field_name": "entity_type",
                 "vals": {"name": "B", "entity_type": "Person",
                          "parent": {"id": parent[0].id}}},
            ],
        })

        self.assertIn("records", result)
        self.assertEqual(len(result["records"]), 2, "one answer per record, no more")
        # First: a Company cannot sit under a parent, so the effect cleared it.
        self.assertIsNone(result["records"][0].get("parent"))
        # Second: a Person keeps theirs — the effect changed nothing, so nothing came back.
        self.assertNotIn("parent", result["records"][1])

    async def test_a_batch_of_one_matches_the_single_record_call(self):
        """The equivalence that keeps the two paths from drifting."""
        parent = await get_model("Contact").create(name="Solo Parent", entity_type="Company")
        vals = {"name": "Solo", "entity_type": "Company", "parent": {"id": parent[0].id}}

        single = await self._effect(
            {"init_mode": False, "field_name": "entity_type", "vals": dict(vals)}
        )
        batched = await self._effect(
            {"init_mode": False,
             "records": [{"field_name": "entity_type", "vals": dict(vals)}]}
        )

        self.assertEqual(batched["records"][0], single)

    async def test_a_single_record_call_is_unchanged(self):
        """The old shape still answers the old way — no `records` wrapper around it."""
        result = await self._effect(
            {"init_mode": False, "field_name": "entity_type",
             "vals": {"name": "Plain", "entity_type": "Company"}}
        )
        self.assertNotIn("records", result)

    async def test_an_empty_batch_is_an_empty_answer_not_an_error(self):
        result = await self._effect({"init_mode": False, "records": []})
        self.assertEqual(result, {"records": []})
