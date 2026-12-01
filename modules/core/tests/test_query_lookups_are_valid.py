# SPDX-License-Identifier: Apache-2.0
"""No module may query with a lookup operator the ORM does not have.

A wrong operator is not caught by anything until the line runs. It parses, it imports, it
passes every test that never reaches it — and then it raises `ValidationError: Invalid
operator` in front of a customer. Checkout shipped with `name__ilike`, which is SQL's
spelling rather than this ORM's (`iexact`), so confirming an order returned 400 for anyone
whose address resolution reached that branch.

The failure mode is what makes it worth a gate: `ilike` is a real operator in Postgres and in
most ORMs, so it reads as correct to anyone reviewing it, and the code path only executes
when a specific field is filled in.

Scans for `<field>__<suffix>=` in module Python and checks the suffix against the engine's
own operator set, so this test cannot drift from what the ORM actually accepts.

Run: ./fullfinity-server -c config.yaml test --module core -k query_lookups
"""

import glob
import os
import re

# The set the KWARG lookup path validates against. There is a second, smaller set
# (`q_expression_utils.Q_OPERATORS`) used when parsing Q-expression STRINGS, and it does
# not contain `iexact` — reading that one would have made this test reject the very fix it
# exists to enforce.
from fullfinity.engine.Q import _LOOKUP_MAPPINGS
from fullfinity.engine.testing import TestCase

_MODULES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# `foo__bar=` where bar is a bare word — either an operator or a relation hop. Relation hops
# are the reason this cannot simply reject unknown suffixes: `order__company=` is a traversal,
# not an operator. Only a suffix that LOOKS like an operator is judged.
_LOOKUP = re.compile(r"\b([a-z_][a-z0-9_]*)__([a-z]+)\s*=(?!=)")

# Spellings that exist in SQL or in another ORM and are easy to reach for, each mapped to
# what this ORM calls it. A suffix here is always wrong; anything else unknown is assumed to
# be a relation hop and left alone.
_WRONG_SPELLINGS = {
    "ilike": "iexact (exact, case-insensitive) or icontains (substring)",
    "like": "eq or contains",
    "exact": "eq",
    "regex": "not supported — filter in Python",
    "iregex": "not supported — filter in Python",
    "range": "gte with lte",
    "year": "not supported — compare against a date range",
    "month": "not supported — compare against a date range",
    "day": "not supported — compare against a date range",
    "notin": "nin",
    "not_in": "nin",
    "startwith": "startswith",
    "endwith": "endswith",
}


class TestQueryLookupsAreValid(TestCase):
    def _module_sources(self):
        for path in glob.glob(os.path.join(_MODULES_DIR, "**", "*.py"), recursive=True):
            if os.sep + "tests" + os.sep in path:
                continue  # a test may name a bad operator deliberately, as this one does
            yield path

    def test_no_module_uses_an_operator_the_orm_does_not_have(self):
        offenders = []
        for path in sorted(self._module_sources()):
            with open(path, "r", encoding="utf-8") as fh:
                for number, line in enumerate(fh, 1):
                    if line.lstrip().startswith("#"):
                        continue
                    for _field, suffix in _LOOKUP.findall(line):
                        if suffix in _LOOKUP_MAPPINGS or suffix not in _WRONG_SPELLINGS:
                            continue
                        offenders.append(
                            f"{os.path.relpath(path, _MODULES_DIR)}:{number} "
                            f"__{suffix} → use {_WRONG_SPELLINGS[suffix]}"
                        )
        self.assertFalse(
            offenders,
            f"{len(offenders)} quer(y/ies) use an operator this ORM does not have. Nothing "
            f"catches these until the line runs, and then it raises in front of a user:\n  "
            + "\n  ".join(offenders[:15]),
        )

    def test_the_operator_set_is_the_engine_s_own(self):
        """Guards the audit twice over. A hardcoded copy would go stale as the ORM gains
        operators and start failing correct code — and reading the WRONG engine set would be
        worse: `q_expression_utils.Q_OPERATORS` parses Q-expression strings and lacks
        `iexact`, so an audit built on it would reject the correct spelling."""
        self.assertIn("iexact", _LOOKUP_MAPPINGS)
        self.assertNotIn("ilike", _LOOKUP_MAPPINGS)
