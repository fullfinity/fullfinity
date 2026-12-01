# SPDX-License-Identifier: Apache-2.0
"""`resolve` compares the fields INSIDE a model being renamed.

A renamed model read as one model-level event, so its fields were never compared: a field
renamed in the same change was snapshotted as a new field, and replay renamed the table, kept
the old column and added the new one empty — the links in it lost with no error anywhere. (Found
renaming AnalyticTag/AnalyticDistribution to DimensionValue/DimensionSplit, whose `analytic_tag`
link became `dimension_value`.) A relation whose TARGET is renamed is not a retype: the table
rename carries every row.
"""
import os
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

from fullfinity.engine.schema_baseline import model_diff, rename_candidates, diff_surface, added_fields
from fullfinity.engine.testing import TestCase

_SERVER = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "fullfinity-server")


def _server():
    loader = SourceFileLoader("fullfinity_server_under_test", os.path.abspath(_SERVER))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def _model(table, **fields):
    return {"__module__": "m", "__table__": table, **fields}


BASELINE = {
    "OldValue": _model("oldvalue", name={"type": "Char", "max_length": 255, "related_model": None}),
    "OldSplit": _model("oldsplit", old_link={"type": "ManyToOne", "max_length": None, "related_model": "OldValue"},
                       percent={"type": "Float", "max_length": None, "related_model": None}),
}
CURRENT = {
    "NewValue": _model("newvalue", name={"type": "Char", "max_length": 255, "related_model": None}),
    "NewSplit": _model("newsplit", new_link={"type": "ManyToOne", "max_length": None, "related_model": "NewValue"},
                       percent={"type": "Float", "max_length": None, "related_model": None}),
}


class TestRenamedModelFields(TestCase):
    def _uncovered(self, renames):
        server = _server()
        decisions = {"renames": renames, "deletes": set(), "complex": {}, "choice_renames": {},
                     "choice_clears": set(), "choice_complex": {},
                     "rename_models": {"OldValue": "NewValue", "OldSplit": "NewSplit"}, "delete_models": set()}
        models = model_diff(BASELINE, CURRENT)
        drift = diff_surface(BASELINE, CURRENT)
        return server._uncovered_drift(BASELINE, CURRENT, drift, [], models, added_fields(BASELINE, CURRENT),
                                       decisions, False, rename_candidates,
                                       lambda model, base, cur: [])

    def test_a_field_renamed_inside_a_renamed_model_must_be_declared(self):
        uncovered = self._uncovered({})
        self.assertEqual(len(uncovered), 1, uncovered)
        self.assertIn("removed field NewSplit.old_link", uncovered[0])

    def test_declaring_it_covers_it_and_a_renamed_target_is_not_a_retype(self):
        self.assertEqual(self._uncovered({("NewSplit", "old_link"): "new_link"}), [])
