# SPDX-License-Identifier: Apache-2.0
"""A read-only embedded list whose rows open must have a Form to open into.

Pins the gate behind `check --only view-refs` (`engine/embedded_row_form_gate.py`): it fails
on a read-only embed of a model with no Form view, and accepts each of the answers to it —
a Form view, a named `form_identifier`, `opensRecord: false`, or an editable list (whose rows
are edited in place, and on a small screen in a dialog built from the list's columns).
"""

from fullfinity.engine.embedded_row_form_gate import embedded_rows_without_form
from fullfinity.engine.testing import TestCase

REGISTRY = {
    "Order": {"fields": {"lines": {"type": "OneToMany", "related_model": "OrderLine"}}},
    "OrderLine": {"fields": {}},
}


def _views(embed_props, *, line_form=False, list_root=None):
    views = [
        {
            "identifier": "order_form",
            "type": "Form",
            "model": "Order",
            "module": "demo",
            "file": "demo/views/order.yaml",
            "arch": [{"type": "field", "name": "lines", "properties": {"view": "line_list", **embed_props}}],
        },
        {
            "identifier": "line_list",
            "type": "List",
            "model": "OrderLine",
            "module": "demo",
            "file": "demo/views/order.yaml",
            "arch": [{**(list_root or {}), "content": [{"type": "field", "name": "name"}]}],
        },
    ]
    if line_form:
        views.append({"identifier": "line_form", "type": "Form", "model": "OrderLine", "module": "demo",
                      "file": "demo/views/order.yaml", "arch": []})
    return views


class TestEmbeddedRowFormGate(TestCase):
    async def test_a_read_only_embed_of_a_formless_model_fails(self):
        findings = embedded_rows_without_form(_views({}), REGISTRY)
        self.assertEqual(len(findings), 1, findings)
        self.assertIn("OrderLine", findings[0])
        # `editable: false` is read-only too.
        self.assertEqual(len(embedded_rows_without_form(_views({"editable": False}), REGISTRY)), 1)

    async def test_each_answer_is_accepted(self):
        for label, views in (
            ("a Form view", _views({}, line_form=True)),
            ("a named form", _views({"ctx": {"form_identifier": "x"}})),
            ("opensRecord: false", _views({"opensRecord": False})),
            ("an inline-editable embed", _views({"editable": True})),
            ("a list editable at its root", _views({}, list_root={"editable": True})),
        ):
            self.assertEqual(embedded_rows_without_form(views, REGISTRY), [], label)

    async def test_view_refs_runs_the_gate(self):
        """The shipped tree is judged by `check --only view-refs`, which builds the composed
        registry the gate needs; this pins that the command calls it."""
        import os

        repo = os.path.abspath(__file__)
        for _ in range(5):
            repo = os.path.dirname(repo)
        source = open(os.path.join(repo, "fullfinity-server")).read()
        start = source.index("async def check_view_refs_cmd")
        body = source[start: source.index("\ndef ", start)]
        self.assertIn("embedded_rows_without_form(", body)
