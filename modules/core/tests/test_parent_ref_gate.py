# SPDX-License-Identifier: Apache-2.0
"""A child's `_parent.<field>` filter must find `<field>` on the form embedding the child.

The browser resolves `_parent.x` from the parent FORM's values, and a reference with no value
drops its condition — so a filter whose parent field is missing from the form quietly stops
filtering, and the picker offers everything. Nothing raises anywhere. The invoice line's
product filter (`_parent.is_sale_document`) is the case that prompted this: remove the hidden
flag from the invoice form and customer invoices offer unsellable products again.

Pinned both ways: the shipped tree is clean, and a fixture module whose form omits the field
is reported.
"""

import os
import pathlib
import tempfile
import textwrap

from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_parent_refs_on_forms

_MODELS = '''
from fullfinity.engine.base import *

class Probe(Model):
    _verbose_name = "Probe"
    name = Char(max_length=50)
    side = Boolean(default=False)
    lines = OneToMany("ProbeLine", related_name="probe")

class ProbeLine(Model):
    _verbose_name = "Probe Line"
    probe = ManyToOne("Probe", related_name="lines", on_delete="CASCADE")
    other = ManyToOne("Probe", related_name="others", on_delete="SET NULL",
                      filter="Q(side__in=[True, _parent.side])")
'''


def _form(with_side):
    side = "\n  - type: field\n    name: side\n    properties:\n      visible: false" if with_side else ""
    return textwrap.dedent(
        """\
        - data_type: UiView
          name: probe_form_view
          identifier: probe_form_view
          type: Form
          model: Probe
          arch:
          - type: field
            name: name
          - type: field
            name: lines
            properties:
              widget: List
        """
    ).rstrip("\n") + side + "\n"


def _fixture(root, with_side):
    module = pathlib.Path(root, "fullfinity", "modules", "probe_parent_refs")
    (module / "models").mkdir(parents=True)
    (module / "views").mkdir()
    (module / "manifest.yaml").write_text("identifier: probe_parent_refs\nname: Probe\ndepends: []\n")
    (module / "models" / "probe.py").write_text(_MODELS)
    (module / "views" / "views.yaml").write_text(_form(with_side))


class ParentRefGateTest(TestCase):
    async def test_a_parent_field_missing_from_the_form_is_reported(self):
        with tempfile.TemporaryDirectory() as root:
            _fixture(root, with_side=False)
            violations = [v for v in check_parent_refs_on_forms(root) if "probe_form_view" in v]
        self.assertEqual(len(violations), 1, violations)
        self.assertIn("_parent.side", violations[0])

    async def test_a_hidden_parent_field_is_enough(self):
        with tempfile.TemporaryDirectory() as root:
            _fixture(root, with_side=True)
            violations = [v for v in check_parent_refs_on_forms(root) if "probe_form_view" in v]
        self.assertEqual(violations, [])

    async def test_the_tree_is_clean(self):
        # .../fullfinity/modules/core/tests/<file> -> the repo root, five levels up.
        repo_root = str(pathlib.Path(__file__).resolve().parents[4])
        violations = check_parent_refs_on_forms(repo_root)
        self.assertEqual(violations, [], "\n".join(violations))
