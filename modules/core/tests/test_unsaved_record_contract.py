# SPDX-License-Identifier: Apache-2.0
"""What `Model.new()` promises, whatever builds the record underneath.

A wizard shows rows the user edits BEFORE anything is saved — an editable grid of
in-memory lines (`WizardLine.new(...)`, `ConfigLine.new(...)`). Roughly three dozen
wizards do this, and the contract they rely on had almost no coverage: disabling the
temp-id that gives unsaved rows distinct identity broke it across 537 tests in sales,
invoicing and sale_inventory, and exactly ONE noticed — a batch-payment test someone
wrote for that specific screen.

The symptom of a break is not an exception. It is two grid rows sharing an id, so the
client treats them as one row: edit one and the other changes, delete one and both go.

These assert the CONTRACT, not the implementation. `Model.new()` is the public API and
stays; what constructs the record behind it is free to change, and these are what say
whether that change was safe.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k unsaved_record
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestUnsavedRecordContract(TestCase):
    def _transient_models(self, limit=25):
        env = env_ctx.get()
        out = []
        for name, model in sorted(env.model_cache.items()):
            if not getattr(model, "_transient", False):
                continue
            out.append((name, model))
            if len(out) >= limit:
                break
        return out

    async def test_unsaved_rows_get_distinct_identities(self):
        """Two rows in one grid must never share an id. This is the break that shipped
        past 536 of 537 tests."""
        models = self._transient_models()
        self.assertGreater(len(models), 0, "no transient models installed — nothing asserted")

        checked = 0
        for name, model in models:
            try:
                rows = [await model.new({}), await model.new({}), await model.new({})]
            except Exception:
                continue          # a wizard that refuses an empty payload is not the subject
            ids = [r.id for r in rows]
            checked += 1
            self.assertEqual(
                len(set(ids)), len(ids),
                f"{name}: three unsaved rows share identities {ids} — a grid would collide "
                f"them into one row, so editing or deleting one hits the others",
            )
            self.assertTrue(
                all(i is not None for i in ids),
                f"{name}: an unsaved row has no id at all, so the client cannot address it",
            )
        self.assertGreater(checked, 0, "no transient model accepted an empty payload")

    async def test_values_passed_in_are_readable_back(self):
        """The other half: a wizard sets fields on its lines and reads them back before
        any save. A record that drops them is useless to the screen it drives."""
        from fullfinity.engine.fields import Char, Text

        models = self._transient_models()
        checked = 0
        for name, model in models:
            field_name = next(
                (
                    fn
                    for fn, f in model._fields.items()
                    if isinstance(f, (Char, Text))
                    and not getattr(f, "calculate", None)
                    and not getattr(f, "related_field", None)
                    and (getattr(f, "max_length", None) or 64) >= 8
                ),
                None,
            )
            if field_name is None:
                continue
            try:
                row = await model.new({field_name: "unsaved-probe"})
            except Exception:
                continue
            checked += 1
            self.assertEqual(
                getattr(row, field_name, None), "unsaved-probe",
                f"{name}.{field_name}: the value handed to new() is not readable back",
            )
        self.assertGreater(checked, 0, "no transient model exposed a writable text field")

    async def test_a_supplied_identity_is_preserved(self):
        """A row round-tripping from the client carries its id back. Reassigning one would
        detach the edit from the row it belongs to."""
        models = self._transient_models()
        checked = 0
        for name, model in models:
            try:
                row = await model.new({"id": -424242})
            except Exception:
                continue
            checked += 1
            self.assertEqual(
                row.id, -424242,
                f"{name}: an id supplied by the client was replaced, so the row the user "
                f"edited is not the row that comes back",
            )
        self.assertGreater(checked, 0, "no transient model accepted a supplied id")
