# SPDX-License-Identifier: Apache-2.0
"""The access registry's INDEXES, and the write-path re-entrancy they exist beside.

`build_access_registry` merges each user's permissions once, at build. It used to publish
only flat lists, so every un-elevated query re-derived what it needed by scanning them:
`_model_access_denial` walked `model_access` to find one model, `_record_rule_q` walked
`record_rules` to find one model's rules, and the record-rule eval context rebuilt the
`readable_models` set from the whole ACL list — per query, whether or not any rule named it.

The indexes are additive: the flat lists stay exactly as they were, because module code
iterates them. These tests pin the two halves that could silently drift — the indexes must
agree with the lists they were derived from, and the hot paths must actually read them.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestAccessRegistryIndexes(TestCase):
    # `core_internal` is the base internal group. NOT "core_user" — no such group exists,
    # and act_as_role happily builds a user with no groups at all, so the mistake surfaces
    # later as an empty registry entry rather than as an error.
    ROLE = "core_internal"

    def _entry(self):
        entry = self.env.user_registry.get(self.env.user_id)
        self.assertIsNotNone(entry, "the acting user has no access registry entry")
        return entry

    async def test_by_name_index_agrees_with_the_flat_list(self):
        """`model_access_by_name` is the same data as `model_access`, keyed.

        If these disagree, a permission is granted or refused depending on which one the
        caller happened to read — the exact class of drift the index could introduce.
        """
        async with self.act_as_role(self.ROLE):
            entry = self._entry()
            flat = {ma["model"]: ma for ma in entry["model_access"]}
            self.assertEqual(
                set(flat), set(entry["model_access_by_name"]),
                "model_access_by_name covers a different set of models than model_access",
            )
            for model, ma in flat.items():
                for operation in ("read", "create", "update", "delete"):
                    self.assertEqual(
                        ma[operation], entry["model_access_by_name"][model][operation],
                        f"{model}.{operation} differs between the list and the index",
                    )

    async def test_readable_models_agrees_with_the_flat_list(self):
        """The precomputed readable set is what the per-query comprehension produced."""
        async with self.act_as_role(self.ROLE):
            entry = self._entry()
            derived = {ma["model"] for ma in entry["model_access"] if ma["read"]}
            self.assertEqual(derived, set(entry["readable_models"]))

    async def test_rules_by_model_agrees_with_the_flat_list(self):
        """Every rule is reachable through the index, under its own model, exactly once."""
        async with self.act_as_role(self.ROLE):
            entry = self._entry()
            flat = {}
            for rule in entry["record_rules"]:
                flat.setdefault(rule["model"], []).append(rule)
            self.assertEqual(set(flat), set(entry["record_rules_by_model"]))
            for model, rules in flat.items():
                self.assertEqual(
                    [r["rule"] for r in rules],
                    [r["rule"] for r in entry["record_rules_by_model"][model]],
                )

    async def test_model_access_denial_reads_the_index(self):
        """The decision must come from the index — not from a scan that happens to agree.

        Emptying the flat list alone must not change the verdict; emptying the index must.
        Without this, the optimisation could be reverted by accident and nothing would fail.
        """
        Params = get_model("Params")
        async with self.act_as_role(self.ROLE):
            entry = self._entry()
            before = Params.probe_access("read")

            saved_list = entry["model_access"]
            entry["model_access"] = []
            try:
                self.assertEqual(
                    Params.probe_access("read"), before,
                    "the flat list is still driving the model-access decision",
                )
            finally:
                entry["model_access"] = saved_list

            saved_index = entry["model_access_by_name"]
            entry["model_access_by_name"] = {}
            try:
                self.assertFalse(
                    Params.probe_access("read"),
                    "emptying the index did not change the verdict — it is not being read",
                )
            finally:
                entry["model_access_by_name"] = saved_index
