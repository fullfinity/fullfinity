# SPDX-License-Identifier: Apache-2.0
"""A model moved into a module its owner depends on is not a removal — `split_model_moves`.

Without it the schema gate read the move as "removed model", and the only ledger entry that
fits a removed model, `delete_model`, DROPS the table on every database that replays it.
"""
from fullfinity.engine.schema_baseline import dependency_closure, split_model_moves
from fullfinity.engine.testing import TestCase


def _entry(module, table, **fields):
    entry = {"__module__": module, "__table__": table}
    for name, ftype in fields.items():
        entry[name] = {"type": ftype, "module": module, "max_length": None, "related_model": None}
    return entry


MODULES = [
    {"identifier": "core", "dependencies": []},
    {"identifier": "sales", "dependencies": ["core"]},
    {"identifier": "studio", "dependencies": ["sales"]},
    {"identifier": "other", "dependencies": ["core"]},
]


class SchemaModelMoveTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.deps = dependency_closure(MODULES)
        self.baseline = {"Thing": _entry("studio", "thing", name="Char", qty="Integer")}

    def test_closure_is_transitive(self):
        self.assertEqual(self.deps["studio"], {"sales", "core"})
        self.assertEqual(self.deps["core"], set())

    def test_move_into_a_dependency_is_not_a_removal(self):
        surface = {"Thing": _entry("core", "thing", name="Char", qty="Integer", extra="Text")}
        removed, moved, breaks = split_model_moves(["Thing"], self.baseline, surface, "studio", self.deps["studio"])
        self.assertEqual((removed, moved, breaks), ([], [("Thing", "core")], []))

    def test_move_out_of_the_dependency_chain_is_a_removal(self):
        # `other` may not be installed where `studio` is, so the table would lose its owner.
        surface = {"Thing": _entry("other", "thing", name="Char", qty="Integer")}
        removed, moved, _ = split_model_moves(["Thing"], self.baseline, surface, "studio", self.deps["studio"])
        self.assertEqual((removed, moved), (["Thing"], []))

    def test_a_new_table_is_a_removal(self):
        surface = {"Thing": _entry("core", "thing_v2", name="Char", qty="Integer")}
        removed, moved, _ = split_model_moves(["Thing"], self.baseline, surface, "studio", self.deps["studio"])
        self.assertEqual((removed, moved), (["Thing"], []))

    def test_a_model_that_is_gone_is_a_removal(self):
        removed, moved, _ = split_model_moves(["Thing"], self.baseline, {}, "studio", self.deps["studio"])
        self.assertEqual((removed, moved), (["Thing"], []))

    def test_a_field_dropped_during_the_move_is_reported(self):
        surface = {"Thing": _entry("core", "thing", name="Char", qty="Float")}
        surface["Thing"].pop("qty")
        removed, moved, breaks = split_model_moves(["Thing"], self.baseline, surface, "studio", self.deps["studio"])
        self.assertEqual(moved, [("Thing", "core")])
        self.assertEqual(len(breaks), 1)
        self.assertIn("Thing.qty", breaks[0])

    def test_a_field_retyped_during_the_move_is_reported(self):
        surface = {"Thing": _entry("core", "thing", name="Char", qty="Char")}
        _removed, _moved, breaks = split_model_moves(["Thing"], self.baseline, surface, "studio", self.deps["studio"])
        self.assertEqual(len(breaks), 1)
        self.assertIn("retyped", breaks[0])
