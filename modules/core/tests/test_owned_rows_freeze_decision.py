# SPDX-License-Identifier: Apache-2.0
"""Every freeze rule on a record that OWNS rows says whether those rows freeze with it.

A rule with `rows: True` hands its freeze to every model the record owns (a stored
`ManyToOne` with `on_delete="CASCADE"`) that declares no rule of its own — a Done transfer's
demand rows, a Posted entry's lines (`Env._derive_owner_freezes`). `rows: False` keeps them
editable: a rule that locks a few fields while the record is LIVE (an Active gift card) must
not stop the rows under it from moving.

Left unsaid, the rows stay editable and nothing says so — which is how a finished transfer's
plans and a finished manufacturing order's components took any edit. And a wrong guess
cannot be caught by the rest of the suite either way: tests run elevated, where no freeze
fires. So the decision is required, here, of every first-party rule that has rows to decide
about. Third-party rules default to `False` (what they did before the key existed).

Needs the modules whose models it judges, so it is meaningful on a full install (CI's).
"""

import os

from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import ManyToOne
from fullfinity.engine.gate_scope import MODULE_ROOTS
from fullfinity.engine.models import controlled_edits_declared, inherits_owner_freeze
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
)


def _first_party(module) -> bool:
    return bool(module) and any(os.path.isdir(os.path.join(REPO_ROOT, root, module)) for root in MODULE_ROOTS)


def undecided_rules(model_cache) -> list:
    """`Model.rule_id (owns A, B)` for each first-party rule with owned rows and no `rows`."""
    classes = {}
    for name, model_class in model_cache.items():
        classes.setdefault(id(model_class), (name, model_class))
    owned: dict = {}
    for _id, (name, model_class) in classes.items():
        if not inherits_owner_freeze(model_class):
            continue
        for field in getattr(model_class, "_fields", {}).values():
            if (
                isinstance(field, ManyToOne)
                and field.on_delete == "CASCADE"
                and getattr(field, "store", True)
                and field.related_model != name
            ):
                owned.setdefault(field.related_model, set()).add(name)
    findings = []
    for _id, (name, model_class) in sorted(classes.items(), key=lambda item: item[1][0]):
        if not owned.get(name) or not controlled_edits_declared(model_class):
            continue
        if not _first_party(getattr(model_class, "_module", None)):
            continue
        for rule in getattr(model_class, "_controlled_edits", None) or []:
            if rule.get("condition") and not rule.get("owner") and "rows" not in rule:
                findings.append(f"{name}.{rule['id']} (owns {', '.join(sorted(owned[name]))})")
    return findings


class TestOwnedRowsFreezeDecision(TestCase):
    async def test_every_rule_with_owned_rows_decides(self):
        findings = undecided_rules(env_ctx.get().model_cache)
        self.assertEqual(
            findings,
            [],
            "these freeze rules own rows but do not say whether the rows freeze with the record — "
            "add `rows: True` (the record is finished; its rows are parts of it) or `rows: False` "
            "(the rule locks a live record, and its rows must keep moving):\n  " + "\n  ".join(findings),
        )

    async def test_a_derived_rule_reaches_the_rows(self):
        """`Transfer`'s Done rule says `rows: True`, so its plans carry it, restated."""
        plan = env_ctx.get().model_cache.get("TransferPlan")
        if plan is None:
            self.skipTest("inventory is not installed")
        conditions = [r["condition"] for r in plan._controlled_edits or [] if r.get("owner") == "transfer"]
        self.assertTrue(conditions, "TransferPlan inherited no freeze from Transfer")
        self.assertTrue(all("transfer__state" in c for c in conditions), conditions)
