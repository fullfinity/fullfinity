# SPDX-License-Identifier: Apache-2.0
"""A record rule that restricts nothing is not compiled into the query.

Sixteen shipped rules are `Q(id__gte=0)` — permit-everything rules that exist only because
a portal or public grant is required to carry one. Every query their holders made still
paid for them: a predicate for Postgres to evaluate and a Q-to-SQL parse in Python, to
filter out exactly no rows. Recognising them lets the query go out unrestricted, which is
what the rule already said.

The safety property is simple and absolute: **eliding a rule must be indistinguishable
from applying it.** So these tests assert both halves — that only genuine
permit-everything rules are recognised, and that the ones which are return the identical
row set either way. A false positive here silently drops a real security filter, which no
benchmark and no functional test would notice.

Nothing about the analysis looks at data. It rests on one structural fact: a persisted
row's primary key is a positive serial, so the lowest id any query can return is 1.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.models import _rule_string_admits_every_row, elevate
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase

# (rule as authored, may it be elided?)
CLASSIFICATIONS = [
    ("Q(id__gte=0)", True),
    ("Q(id__gt=0)", True),
    ("Q(id__gte=1)", True),
    ("Q(id__gte=-5)", True),
    ("Q(id__isnotnull=True)", True),
    ("Q(id__gte=0) | Q(color__eq=1)", True),        # OR: one permissive branch is enough
    # Everything below restricts something and must still be compiled in.
    ("Q(id__gt=1)", False),                          # excludes id=1
    ("Q(id__gte=2)", False),
    ("Q(id__lt=100)", False),
    ("Q(id__lte=0)", False),
    ("Q(id__isnull=True)", False),
    ("Q(name__eq='x')", False),
    ("Q(id__gte=0) & Q(name__eq='x')", False),       # AND: the restriction survives
    ("~Q(id__gte=0)", False),                        # negation is never analysed
    ("Q(company__id__in=cids)", False),              # depends on request context
    ("Q(created_by=uid)", False),
]


class TestRecordRuleTautologyElision(TestCase):
    async def test_only_permissive_rules_are_elided(self):
        for expression, may_elide in CLASSIFICATIONS:
            self.assertEqual(
                _rule_string_admits_every_row(expression), may_elide,
                f"{expression!r} was classified wrongly — eliding a restrictive rule "
                f"drops a security filter, keeping a permissive one only costs a predicate",
            )

    async def test_an_elided_rule_returns_the_same_rows_as_applying_it(self):
        """The property that makes the optimisation legitimate, checked against real rows."""
        Category = get_model("ContactCategory")
        with elevate():
            await Category.create([{"name": f"Elision Probe {i}"} for i in range(5)])
            unrestricted = set(await Category.filter().values_list("id", flat=True).all())
            self.assertTrue(unrestricted, "no rows to compare against")

            for expression, may_elide in CLASSIFICATIONS:
                if not may_elide:
                    continue
                applied = set(
                    await Category.filter(eval_q(expression, {}))
                    .values_list("id", flat=True).all()
                )
                self.assertEqual(
                    applied, unrestricted,
                    f"{expression!r} is elided but excludes "
                    f"{sorted(unrestricted - applied)[:5]} — eliding it drops real rows",
                )

    async def test_a_restrictive_id_rule_really_does_restrict(self):
        """Guards the boundary: `id > 1` excludes a row, so it must never be elided."""
        Category = get_model("ContactCategory")
        with elevate():
            await Category.create([{"name": f"Boundary Probe {i}"} for i in range(3)])
            all_ids = set(await Category.filter().values_list("id", flat=True).all())
            lowest = min(all_ids)
            kept = set(
                await Category.filter(eval_q(f"Q(id__gt={lowest})", {}))
                .values_list("id", flat=True).all()
            )
        self.assertNotIn(lowest, kept, "the fixture cannot demonstrate exclusion")
        self.assertFalse(
            _rule_string_admits_every_row(f"Q(id__gt={lowest})"),
            "a rule that demonstrably excludes a row was classified as permit-everything",
        )
