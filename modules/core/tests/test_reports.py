# SPDX-License-Identifier: Apache-2.0
"""Engine-level tests for the report system: template-inheritance operations, the
data_method contract, translation, and barcode/QR helpers. Model-specific end-to-end
rendering lives in the owning modules (sales, invoicing)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.reports import call_report_data_method
from fullfinity.engine.template_compiler import parse_extension_directives, apply_operations
from fullfinity.engine.jinja_filters import qr_data_uri, barcode_data_uri


class TestReportEngine(TestCase):
    async def test_inheritance_attributes_and_move(self):
        """attributes (+=/-=/=) and move operations transform the template correctly."""
        base = '<div class="totals muted" id="t">X</div><div class="sig">S</div>'
        ext = (
            '{% inherit "x" %}\n'
            '{% attributes ".totals" %}\nclass += "hl"\nclass -= "muted"\ndata-k = "v"\n{% endattributes %}\n'
            '{% move ".totals" after=".sig" %}\n'
        )
        ops = parse_extension_directives(ext)["operations"]
        out = apply_operations(base, ops)
        self.assertIn("hl", out)
        self.assertNotIn("muted", out)
        self.assertIn('data-k="v"', out)
        self.assertLess(out.index("sig"), out.index('id="t"'))  # moved after signature

    async def test_inheritance_add_replace_remove_still_work(self):
        """Existing operations are unaffected by the new ones."""
        base = '<div class="a">A</div><div class="b">B</div><div class="c">C</div>'
        ext = (
            '{% inherit "x" %}\n'
            '{% add after=".a" %}<div class="x">X</div>{% endadd %}\n'
            '{% replace name=".b" %}<div class="b2">B2</div>{% endreplace %}\n'
            '{% remove name=".c" %}\n'
        )
        ops = parse_extension_directives(ext)["operations"]
        out = apply_operations(base, ops)
        self.assertIn('class="x"', out)
        self.assertIn("B2", out)
        self.assertNotIn(">C<", out)

    async def test_inheritance_ops_apply_in_document_order(self):
        """A later op may target an element an EARLIER op of a different action type introduced,
        so operations must apply in document order — not grouped by action type. Here an `add`
        targets an anchor a preceding `replace` inserts (the report builder's "drop a field beside
        a base field, then drop another field beside THAT one" gesture). Under the old grouped
        order (all adds, then all replaces) the add ran before the replace, its target didn't
        exist yet, and the second field was silently dropped."""
        base = '<div data-anchor="who">Who</div>'
        ext = (
            '{% inherit "x" %}\n'
            '{% replace name="[data-anchor=who]" %}<div data-anchor="f1">F1</div>{% endreplace %}\n'
            '{% add after="[data-anchor=f1]" %}<div data-anchor="f2">F2</div>{% endadd %}\n'
        )
        ops = parse_extension_directives(ext)["operations"]
        self.assertEqual([o["action"] for o in ops], ["replace", "add"])  # document order preserved
        out = apply_operations(base, ops)
        self.assertIn('data-anchor="f1"', out)
        self.assertIn('data-anchor="f2"', out)  # dropped under the old grouped ordering

    async def test_data_method_contract(self):
        """call_report_data_method raises clearly when the named method is missing."""
        contact = await self._any_contact()
        with self.assertRaises(Exception):
            await call_report_data_method("Contact", contact.id, "no_such_method_xyz")

    async def test_barcode_and_qr_data_uris(self):
        self.assertTrue(qr_data_uri("hello").startswith("data:image/png;base64,"))
        self.assertTrue(barcode_data_uri("SO1", "code128").startswith("data:image/svg+xml;base64,"))
        self.assertEqual(qr_data_uri(""), "")
        self.assertEqual(barcode_data_uri(None), "")

    async def _any_contact(self):
        from fullfinity.engine.base import get_model

        contact = await get_model("Contact").filter().first()
        if not contact:
            contact = await get_model("Contact").create(name="Report Test Contact")
        return contact
