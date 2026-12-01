# SPDX-License-Identifier: Apache-2.0
"""A model's redeclaration of an engine field survives an `__inherit__` extension.

See `models/overrides.py`. Composition merged an extension's inherited copy of the engine
field over the model's own declaration, so the composed `_fields` (what the schema baseline,
the client registry and every field-driven path read) disagreed with the class attribute —
silently.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


def _shape(field):
    return (type(field).__name__, field.store, getattr(field, "max_length", None), field.calculate)


class TestEngineFieldOverrides(TestCase):
    async def test_redeclared_engine_fields_survive_an_extension(self):
        Model_ = get_model("OrmEngineOverride")
        fields = Model_._fields
        self.assertIn("note", fields, "precondition: the __inherit__ extension composed in")
        self.assertTrue(fields["display_name"].store)
        self.assertEqual(fields["display_name"].max_length, 150)
        self.assertEqual(fields["display_name"].calculate, "compute_label")
        self.assertEqual(fields["identifier"].max_length, 120)

    async def test_the_stored_override_is_actually_written(self):
        Model_ = get_model("OrmEngineOverride")
        record = (await Model_.create(name="Widget"))[0]
        await Model_.flush()
        env = env_ctx.get()
        stored = await env.conn.fetchval(
            f'SELECT display_name FROM "{Model_._table_name}" WHERE id = $1', record.id
        )
        self.assertEqual(stored, "[Widget]")

    async def test_every_composed_field_is_its_last_declaration(self):
        """Registry-wide: no composed field may differ from the highest-priority class that
        DECLARES it. Holds for every model, so a regression anywhere fails here."""
        env = env_ctx.get()
        mismatches = []
        for model_name in sorted(env.model_registry):
            try:
                composed = get_model(model_name)
            except Exception:
                continue
            for fname, field in composed._fields.items():
                declarers = [
                    c for c in composed.__mro__
                    if fname in (c.__dict__.get("_declared_fields") or ())
                ]
                if not declarers:
                    continue  # generated (reverse relations, Builder fields) — nothing to compare
                expected = declarers[0].__dict__.get(fname) or declarers[0]._fields[fname]
                if _shape(field)[:3] != _shape(expected)[:3] or (
                    field.calculate != expected.calculate
                ):
                    mismatches.append(f"{model_name}.{fname}: {_shape(field)} != {_shape(expected)}")
        self.assertEqual(mismatches, [])
