# SPDX-License-Identifier: Apache-2.0
"""A M2M's two endpoint FKs on its through table are resolved by MATCHING the endpoint
models — never by taking the first two ManyToOne fields positionally.

A custom through model can legitimately carry extra ManyToOne fields: its own (e.g. a
`last_read_message` pointer on a chat membership) or ones another module contributes via
`__inherit__`. Picking the first two FKs positionally would wire the relation to whichever
FK happened to be declared first, silently joining the wrong table. These tests pin the
resolver (`get_through_table_fks`) against that: it ignores extra FKs, and it distrusts a
stored `_through_fields` pair that doesn't actually span the two endpoint models.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.models import get_through_table_fks
from fullfinity.engine.fields import ManyToOne


def _through_fields_with_decoy():
    # A through table linking A <-> B that also carries an unrelated FK `widget` -> Extra,
    # declared FIRST (so a positional pick would grab it).
    return {
        "widget": ManyToOne("Extra", related_name="x", on_delete="SET NULL"),
        "a_fk": ManyToOne("ModelA", related_name="la", on_delete="CASCADE"),
        "b_fk": ManyToOne("ModelB", related_name="lb", on_delete="CASCADE"),
    }


class M2MThroughResolutionTest(TestCase):
    async def test_extra_fk_ignored_when_no_stored_pair(self):
        # Robust matching: with no _through_fields, the resolver matches by endpoint model and
        # ignores the extra `widget` FK entirely.
        fks = get_through_table_fks(_through_fields_with_decoy(), "ModelA", "ModelB", None, None)
        self.assertEqual(fks, ("a_fk", "b_fk"))

    async def test_wrong_stored_pair_is_distrusted(self):
        # A positionally-guessed (wrong) _through_fields that names the decoy must NOT be trusted;
        # the resolver validates it spans the endpoints and falls through to correct matching.
        class ThroughBuggy:
            _through_fields = ("widget", "a_fk")  # spans Extra + ModelA, not ModelA + ModelB

        fks = get_through_table_fks(_through_fields_with_decoy(), "ModelA", "ModelB", None, ThroughBuggy)
        self.assertEqual(fks, ("a_fk", "b_fk"))

    async def test_correct_stored_pair_orders_by_endpoint(self):
        # A valid stored pair is trusted and returned in (current, related) order regardless of
        # how it was stored.
        class ThroughOk:
            _through_fields = ("b_fk", "a_fk")

        fks = get_through_table_fks(_through_fields_with_decoy(), "ModelA", "ModelB", None, ThroughOk)
        self.assertEqual(fks, ("a_fk", "b_fk"))

    async def test_self_referential_preserves_stored_order(self):
        # A self-referential M2M (both endpoints the same model) can't be disambiguated by model
        # match, so the stored order is authoritative and must be preserved.
        tf = {
            "from_user": ManyToOne("User", related_name="a", on_delete="CASCADE"),
            "to_user": ManyToOne("User", related_name="b", on_delete="CASCADE"),
        }

        class ThroughSelf:
            _through_fields = ("from_user", "to_user")

        fks = get_through_table_fks(tf, "User", "User", None, ThroughSelf)
        self.assertEqual(fks, ("from_user", "to_user"))
