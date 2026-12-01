# SPDX-License-Identifier: Apache-2.0
"""A `_follow_fields` path must name a field its own module can guarantee.

The engine resolves these against the model AS COMPOSED, so a base module naming a field an
add-on contributes is fine wherever the add-on happens to be installed and REFUSES TO INSTALL
where it is not. `hr.JobPosition` named `hr_recruitment`'s `recruiter`, so installing `hr`
without recruitment failed outright and took every module downstream of `hr` with it. Nothing
caught it for as long as it shipped, because the runtime can only judge the one combination in
front of it, and every routine combination had recruitment in it.

Three things are pinned: the tree is clean, the gate can actually see the mistake (a scanner
that quietly matches nothing looks exactly like a clean tree), and the shape that FIXES it —
an add-on subscribing its own field from an `__inherit__` fragment — still passes.
"""

import os
import textwrap

import fullfinity
from fullfinity.engine.follow_field_gate import check_follow_fields
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _module(root, name, depends, source):
    """A throwaway module on disk — manifest plus one model file."""
    pkg = os.path.join(root, "fullfinity", "modules", name, "models")
    os.makedirs(pkg)
    manifest = os.path.join(root, "fullfinity", "modules", name, "manifest.yaml")
    with open(manifest, "w", encoding="utf-8") as fh:
        fh.write(f"name: {name}\ndepends: [{', '.join(depends)}]\n")
    with open(os.path.join(pkg, "thing.py"), "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(source))


class TestFollowFieldGate(TestCase):
    async def test_tree_is_clean(self):
        violations = check_follow_fields(REPO_ROOT)
        self.assertEqual(
            violations,
            [],
            "follow paths naming a field their module cannot guarantee:\n" + "\n".join(violations),
        )

    async def test_gate_detects_a_path_into_another_modules_field(self):
        """The exact shape that shipped: the base names a field the add-on contributes."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            _module(tmp, "base_app", [], '''
                class JobPosition(Model):
                    _collaborate = True
                    _follow_fields = ["recruiter.work_contact"]
                    name = Char(max_length=255)
            ''')
            _module(tmp, "add_on", ["base_app"], '''
                class JobPositionExtra(Model):
                    __inherit__ = "JobPosition"
                    recruiter = ManyToOne("Employee", related_name="x", on_delete="SET NULL")
            ''')
            violations = check_follow_fields(tmp)

        self.assertEqual(len(violations), 1, violations)
        self.assertIn("'recruiter'", violations[0])
        self.assertIn(
            "add_on",
            violations[0],
            "the message must name the module that DOES contribute the field — that is the "
            "whole diagnosis, and without it the author only knows something is missing",
        )

    async def test_the_fix_passes(self):
        """Declared on the fragment that owns the field, the same path is correct — the
        engine unions each fragment's list onto the base's."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            _module(tmp, "base_app", [], '''
                class JobPosition(Model):
                    _collaborate = True
                    name = Char(max_length=255)
            ''')
            _module(tmp, "add_on", ["base_app"], '''
                class JobPositionExtra(Model):
                    __inherit__ = "JobPosition"
                    _follow_fields = ["recruiter.work_contact"]
                    recruiter = ManyToOne("Employee", related_name="x", on_delete="SET NULL")
            ''')
            self.assertEqual(check_follow_fields(tmp), [])

    async def test_a_field_on_the_model_itself_is_fine(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            _module(tmp, "solo_app", [], '''
                class Ticket(Model):
                    _collaborate = True
                    _follow_fields = ["assigned_user", "contact"]
                    assigned_user = ManyToOne("User", related_name="t", on_delete="SET NULL")
                    contact = ManyToOne("Contact", related_name="t", on_delete="SET NULL")
            ''')
            self.assertEqual(check_follow_fields(tmp), [])

    async def test_a_non_relational_first_hop_is_refused(self):
        """A follow path has to be walkable to a person; a Char is a dead end."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            _module(tmp, "solo_app", [], '''
                class Ticket(Model):
                    _collaborate = True
                    _follow_fields = ["owner_name"]
                    owner_name = Char(max_length=255)
            ''')
            violations = check_follow_fields(tmp)

        self.assertEqual(len(violations), 1, violations)
        self.assertIn("not a relation", violations[0])
