# SPDX-License-Identifier: Apache-2.0
"""The workflow-lock gate — a model with a workflow status must say what that status locks.

Pins both halves: the shipped tree is clean, and the gate genuinely fails on an undeclared
status (a green gate that cannot go red means nothing). Also pins what it deliberately leaves
alone — a calculated status, a mirrored one, a transient model — and that a declaration on an
`__inherit__` fragment or an explicit empty list both count as a decision.
"""
import os
import tempfile
import textwrap

from fullfinity.engine.testing import TestCase
from fullfinity.engine.gate_scope import MODULE_ROOTS
from fullfinity.engine.workflow_lock_gate import check_workflow_locks

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)


def _tree(files: dict):
    """A throwaway repo with `custom/demo_mod/models/<name>.py` for each entry."""
    tmp = tempfile.TemporaryDirectory()
    models_dir = os.path.join(tmp.name, "custom", "demo_mod", "models")
    os.makedirs(models_dir)
    for name, source in files.items():
        with open(os.path.join(models_dir, f"{name}.py"), "w") as handle:
            handle.write(textwrap.dedent(source))
    return tmp


class TestWorkflowLockGate(TestCase):
    async def test_the_tree_is_clean(self):
        findings = check_workflow_locks(REPO_ROOT)
        self.assertEqual(
            findings, [],
            "a model with a workflow status never decided what it locks:\n  " + "\n  ".join(findings),
        )

    async def test_it_scans_every_module_root(self):
        self.assertIn("custom", MODULE_ROOTS)
        self.assertIn("fullfinity/enterprise", MODULE_ROOTS)

    async def test_it_fails_an_undeclared_status(self):
        with _tree({"order": """
            class Order(Model):
                state = Selection(choices=["Draft", "Done"], default="Draft")
        """}) as tmp:
            findings = check_workflow_locks(tmp)
        self.assertEqual(len(findings), 1)
        self.assertIn("Order.state", findings[0])

    async def test_status_is_a_workflow_field_too(self):
        with _tree({"ticket": """
            class Ticket(Model):
                status = Selection(choices=["Open", "Closed"])
        """}) as tmp:
            self.assertEqual(len(check_workflow_locks(tmp)), 1)

    async def test_an_empty_declaration_is_a_decision(self):
        with _tree({"equipment": """
            class Equipment(Model):
                # A condition, not a workflow: nothing locks.
                _controlled_edits = []
                state = Selection(choices=["Operational", "Scrapped"])
        """}) as tmp:
            self.assertEqual(check_workflow_locks(tmp), [])

    async def test_a_declaration_on_an_extension_counts(self):
        with _tree({
            "order": """
                class Order(Model):
                    state = Selection(choices=["Draft", "Done"])
            """,
            "order_lock": """
                class OrderLock(Model):
                    __inherit__ = "Order"
                    _controlled_edits = [{"condition": "Q(state='Done')", "exclusions": ["state"]}]
            """,
        }) as tmp:
            self.assertEqual(check_workflow_locks(tmp), [])

    async def test_derived_and_transient_statuses_are_out_of_scope(self):
        with _tree({"misc": """
            class Line(Model):
                state = Selection(choices=["Draft", "Done"], related_field="order__state")

            class Summary(Model):
                status = Selection(choices=["Ok", "Late"], calculate="calc_status")

            class Wizard(Model):
                _transient = True
                state = Selection(choices=["Step 1", "Step 2"])
        """}) as tmp:
            self.assertEqual(check_workflow_locks(tmp), [])
