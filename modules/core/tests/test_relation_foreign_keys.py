# SPDX-License-Identifier: Apache-2.0
"""Every stored relation has a real FOREIGN KEY in the database.

`on_delete` is a DDL directive and nothing else. `Model.delete()` issues a plain DELETE and
leaves SET NULL / CASCADE to Postgres, which only performs them as part of a FOREIGN KEY
constraint. So a relation whose constraint was never created is just an integer column
Postgres knows nothing about: deleting the referenced record leaves the referrer pointing at
a row that no longer exists, and nothing anywhere reports it. The symptom surfaces far away
and much later — a form that fails to render because a picker was handed an id with no record
behind it.

That is not hypothetical. Relations contributed to another module's model via `__inherit__`
arrive as an ALTER (ADD COLUMN), and only the CREATE TABLE path fed the deferred-FK pass, so
every inherited relation went without a constraint while the natively-declared half of the
very same model had one. Nothing failed loudly enough to notice.

This is the guardrail: the constraint set is derived from the registry, so it is checked, not
audited by hand.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k relation_foreign_key
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import ManyToOne, OneToOne
from fullfinity.engine.models import all_registered_models
from fullfinity.engine.testing import TestCase


class TestRelationForeignKeys(TestCase):
    async def _installed_tables(self, env):
        rows = await env.conn.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
        return {row["table_name"] for row in rows}

    async def _declared_relations(self, env):
        """(table, column, model, field, on_delete) for every relation that needs an FK."""
        tables = await self._installed_tables(env)
        seen = set()
        relations = []
        for model_class in all_registered_models():
            name = model_class.__name__
            if name in seen:
                continue
            seen.add(name)
            try:
                composed = get_model(name)
            except Exception:
                continue  # model belongs to a module not installed in this database
            if getattr(composed, "_transient", False):
                continue
            table = composed._table_name
            if table not in tables:
                continue
            for field_name, field in (composed._fields or {}).items():
                if not isinstance(field, (ManyToOne, OneToOne)) or not field.store:
                    continue
                # A company-scoped field is a JSONB column and a related_field resolves
                # through another record — neither has an FK column to constrain.
                if getattr(field, "company_scoped", False) or field.related_field:
                    continue
                relations.append(
                    (table, f"{field_name}_id", composed.__name__, field_name, field.on_delete)
                )
        return relations

    async def test_every_stored_relation_has_a_foreign_key(self):
        """A declared relation without an FK means its on_delete is enforced by nobody."""
        env = env_ctx.get()
        rows = await env.conn.fetch(
            """
            SELECT c.conrelid::regclass::text AS tbl, a.attname AS col
              FROM pg_constraint c
              JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
             WHERE c.contype = 'f'
            """
        )
        present = {(row["tbl"].lower().strip('"'), row["col"].lower()) for row in rows}

        missing = [
            f"{model}.{field} ({table}.{column}, on_delete={on_delete})"
            for table, column, model, field, on_delete in await self._declared_relations(env)
            if (table, column) not in present
        ]
        self.assertEqual(
            missing,
            [],
            "These relations declare on_delete but have no FOREIGN KEY, so nothing enforces "
            "it — deleting the referenced record will leave dangling references:\n  "
            + "\n  ".join(missing),
        )

    async def test_no_dangling_references(self):
        """No stored relation points at a record that no longer exists."""
        env = env_ctx.get()
        dangling = []
        for table, column, model, field, _on_delete in await self._declared_relations(env):
            related = get_model(model)._fields[field].related_model
            try:
                related_table = get_model(related)._table_name
            except Exception:
                continue
            count = await env.conn.fetchval(
                f'SELECT count(*) FROM "{table}" t '
                f'LEFT JOIN "{related_table}" p ON p.id = t."{column}" '
                f'WHERE t."{column}" IS NOT NULL AND p.id IS NULL'
            )
            if count:
                dangling.append(f"{model}.{field}: {count} row(s) -> missing {related}")
        self.assertEqual(
            dangling,
            [],
            "Rows reference records that no longer exist:\n  " + "\n  ".join(dangling),
        )
