# SPDX-License-Identifier: Apache-2.0
"""A record rule answered from the row must give EXACTLY what Postgres gives.

Most rules — `Q(company__id__in=cids)`, `Q(user__id__eq=uid)`, `Q(id__gte=0)` — test this
row's id or a foreign key it already carries, so `validate_access` answers them without a
query. On a per-record write loop that removed the last remaining cost of having a rule at
all (a `SELECT` per record).

It is only sound if the two paths agree on every row, so that is what these assert: the
same rule judged both ways, compared row by row. They are also what caught the bug this
narrowness exists for — **reading loses NULL**. The columnar layer returns the type's empty
value rather than None (a NULL `Float` reads as `0.0`, a NULL `Char` as `''`), so
`Q(amount__lt=5)` is false in Postgres for a NULL row and would have been true here, and
`Q(name__isnull=True)` inverted outright. Ordinary scalars therefore go to the database;
only ids, which are never NULL or which really do read as None, are answered locally.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.models import (
    _local_rule_value,
    _rule_answerable_in_memory,
    _UNRESOLVED,
    elevate,
    q_object_to_parsed,
)
from fullfinity.engine.Q import Q
from fullfinity.engine.q_expression_utils import eval_q, evaluate_parsed_q
from fullfinity.engine.testing import TestCase

# (expression, must be answerable from the row alone)
RULE_SHAPES = [
    ("Q(id__gte=0)", True),
    ("Q(id__lt=0)", True),
    ("Q(country__id__gte=0)", True),
    ("Q(country__isnull=True)", True),
    ("Q(country__isnull=False)", True),
    ("Q(id__gte=0) & Q(country__isnull=True)", True),
    ("Q(id__lt=0) | Q(id__gte=0)", True),
    ("~Q(id__lt=0)", True),
    # Must fall back to SQL.
    ("Q(country__name__eq='India')", False),   # second hop
    ("Q(name__contains='Probe')", False),      # operator not whitelisted
    # NULL is not represented faithfully in memory — these must never be answered locally.
    ("Q(name__isnull=True)", False),
    ("Q(name__isnull=False)", False),
]


class TestRecordRuleInMemoryAgreesWithSql(TestCase):
    async def _rows(self):
        Contact = get_model("Contact")
        with elevate():
            await Contact.create([
                {"name": "Rule Probe A"},
                {"name": "Rule Probe B"},
                {"name": "Rule Probe C"},
            ])
            return list(
                await Contact.filter(name__startswith="Rule Probe")
                .with_fields("id", "name", "country")
                .all()
            )

    async def test_in_memory_verdict_matches_sql_on_every_row(self):
        Contact = get_model("Contact")
        rows = await self._rows()
        self.assertTrue(rows, "no probe rows were created")
        ctx = {"uid": self.env.user_id or 1, "cid": None, "company_id": None,
               "cids": [], "contact_id": None, "gids": [], "readable_models": []}

        compared = 0
        for expression, expect_local in RULE_SHAPES:
            rule = eval_q(expression, ctx)
            parsed = q_object_to_parsed(rule)

            self.assertEqual(
                _rule_answerable_in_memory(Contact, rows, parsed), expect_local,
                f"{expression!r} changed which path decides it",
            )
            if not expect_local:
                continue

            with elevate():
                sql_ids = set(
                    await Contact.filter(Q(id__in=[r.id for r in rows]) & rule)
                    .include_archived().values_list("id", flat=True).all()
                )
            for record in rows:
                local = bool(evaluate_parsed_q(
                    parsed, lambda _f, _r=record: _local_rule_value(Contact, _r, _f)))
                self.assertEqual(
                    local, record.id in sql_ids,
                    f"{expression!r} disagrees on Contact#{record.id}: "
                    f"in-memory={local}, sql={record.id in sql_ids}",
                )
                compared += 1
        self.assertGreater(compared, 0, "no verdicts were actually compared")

    async def test_scalar_columns_are_never_resolved_locally(self):
        """The NULL-representation guard, stated directly.

        A NULL Float reads as 0.0 and a NULL Char as '', so no ordinary column may be
        judged in memory — regardless of whether this particular row happens to be NULL.
        """
        Contact = get_model("Contact")
        rows = await self._rows()
        for path in ("name", "email", "active"):
            self.assertIs(
                _local_rule_value(Contact, rows[0], path), _UNRESOLVED,
                f"{path!r} was resolved locally — a NULL in it would be read as a value",
            )

    async def test_id_and_single_hop_fk_are_resolved_locally(self):
        """The other half: the shapes real rules use must NOT quietly fall back."""
        Contact = get_model("Contact")
        rows = await self._rows()
        self.assertEqual(_local_rule_value(Contact, rows[0], "id"), rows[0].id)
        for path in ("country", "country__id"):
            self.assertIsNot(
                _local_rule_value(Contact, rows[0], path), _UNRESOLVED,
                f"{path!r} fell back to SQL — the optimisation is not firing",
            )
        # Two hops and collections stay unresolvable.
        self.assertIs(_local_rule_value(Contact, rows[0], "country__name"), _UNRESOLVED)
